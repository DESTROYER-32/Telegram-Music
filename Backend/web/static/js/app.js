document.addEventListener("DOMContentLoaded", async () => {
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

  // Lyrics surfaces: the desktop drawer and the full-screen player share one renderer.
  const lyricsContainer = document.getElementById("lyrics-scroll-container");

  // Drawers
  const drawerQueue = document.getElementById("drawer-queue");
  const drawerViz = document.getElementById("drawer-visualizer");
  const queueContainer = document.getElementById("queue-container");
  const queueBadgeCount = document.getElementById("queue-badge-count");

  // Responsive controls (mobile mini player, Now Playing, bottom nav)
  // They are wired to the exact same audio engine and state as the desktop dock.
  const mobileUI = {
    miniThumb: document.getElementById("mini-thumb"),
    miniTitle: document.getElementById("mini-title"),
    miniArtist: document.getElementById("mini-artist"),
    miniProgress: document.getElementById("mini-progress-fill"),
    npCover: document.getElementById("np-cover"),
    npTitle: document.getElementById("np-title"),
    npArtist: document.getElementById("np-artist"),
    npSeek: document.getElementById("np-seek"),
    npTimeCurrent: document.getElementById("np-time-current"),
    npTimeTotal: document.getElementById("np-time-total"),
    npArtworkView: document.getElementById("np-artwork-view"),
    npLyricsView: document.getElementById("np-lyrics-view"),
    npLyricsContainer: document.getElementById("np-lyrics-container"),
    npViewArtwork: document.getElementById("np-view-artwork"),
    npViewLyrics: document.getElementById("np-view-lyrics"),
    npScreen: document.getElementById("now-playing-screen"),
    topbar: document.getElementById("stage-topbar"),
    searchWrap: document.getElementById("stage-search-wrap"),
    topbarTitle: document.getElementById("mobile-topbar-title"),
    topbarActions: document.getElementById("stage-topbar-actions"),
    sectionTitle: document.getElementById("mobile-section-title"),
    moreMenu: document.getElementById("mobile-more-menu"),
    moreBtn: document.getElementById("mobile-more-btn"),
    trackMenu: document.getElementById("mobile-track-menu"),
    trackMenuTitle: document.getElementById("mobile-track-menu-title"),
  };

  // Opt-in desktop / tablet full-screen player. Same audio engine, separate IDs.
  const desktopUI = {
    screen: document.getElementById("desktop-now-playing-screen"),
    cover: document.getElementById("desktop-np-cover"),
    title: document.getElementById("desktop-np-title"),
    artist: document.getElementById("desktop-np-artist"),
    seek: document.getElementById("desktop-np-seek"),
    timeCurrent: document.getElementById("desktop-np-time-current"),
    timeTotal: document.getElementById("desktop-np-time-total"),
    artworkView: document.getElementById("desktop-np-artwork-view"),
    lyricsView: document.getElementById("desktop-np-lyrics-view"),
    lyricsContainer: document.getElementById("desktop-np-lyrics-container"),
    viewArtwork: document.getElementById("desktop-np-view-artwork"),
    viewLyrics: document.getElementById("desktop-np-view-lyrics"),
  };

  const nowPlayingSurfaces = [
    {
      artwork: mobileUI.npArtworkView,
      lyrics: mobileUI.npLyricsView,
      artworkTab: mobileUI.npViewArtwork,
      lyricsTab: mobileUI.npViewLyrics,
    },
    {
      artwork: desktopUI.artworkView,
      lyrics: desktopUI.lyricsView,
      artworkTab: desktopUI.viewArtwork,
      lyricsTab: desktopUI.viewLyrics,
    },
  ];

  // A source track keeps its stream ID, but listings collapse by canonical song.
  function trackIdentity(track) {
    return track && (track.canonical_id || track.id) ? String(track.canonical_id || track.id) : "";
  }

  function sameTrack(a, b) {
    const ka = trackIdentity(a);
    const kb = trackIdentity(b);
    return Boolean(ka && ka === kb);
  }

  function trackQualityRank(track) {
    if (!track) return -1;
    const suffixRanks = { flac: 10000, wav: 9800, alac: 9700, ape: 9600, ogg: 7000, opus: 6900, m4a: 6000, aac: 5900, mp3: 5000 };
    const suffix = String(track.suffix || "").toLowerCase().replace(/^\./, "");
    const duration = Number(track.duration || 0);
    const kbps = duration > 0 ? Math.round((Number(track.size || 0) * 8) / duration / 1000) : 0;
    return Number(track.quality_score || (suffixRanks[suffix] || 1000) + Math.min(kbps, 5000) * 10);
  }

  function uniqueTracks(list) {
    const grouped = new Map();
    const order = [];
    (list || []).forEach((track) => {
      if (!track) return;
      let key = trackIdentity(track);
      if (!key) key = `__anon_${order.length}_${Math.random()}`;
      if (!grouped.has(key)) {
        order.push(key);
        grouped.set(key, track);
      } else if (trackQualityRank(track) > trackQualityRank(grouped.get(key))) {
        grouped.set(key, track);
      }
    });
    return order.map((key) => grouped.get(key));
  }

  // Client-side streaming quality preference (owned by the shared preferences sheet).
  const LOSSLESS_SUFFIXES = ["flac", "wav", "alac", "ape", "aiff", "aif"];

  function variantBitrate(variant) {
    const duration = Number(variant && variant.duration || 0);
    if (duration > 0 && variant && variant.size) {
      return Math.round((Number(variant.size) * 8) / duration / 1000);
    }
    return Number(variant && variant.estimated_bitrate || 0);
  }

  function variantSuffix(variant) {
    return String((variant && variant.suffix) || "").toLowerCase().replace(/^\./, "");
  }

  function variantIsLossless(variant) {
    return LOSSLESS_SUFFIXES.includes(variantSuffix(variant));
  }

  function balancedQualityScore(variant) {
    const kbps = variantBitrate(variant);
    if (!kbps) return 0;
    if (kbps >= 256 && kbps <= 320) return 1000;
    if (kbps > 320) return Math.max(0, 1000 - (kbps - 320));
    return Math.max(0, 1000 - (256 - kbps) * 2);
  }

  function streamVariantFor(track) {
    const variants = (track && Array.isArray(track.variants) && track.variants.length)
      ? track.variants.filter((variant) => variant && variant.id)
      : (track && track.id ? [track] : []);
    if (!variants.length) return track;

    const byQuality = (a, b) => trackQualityRank(b) - trackQualityRank(a);
    const mode = window.getStreamQualityMode();

    if (mode === "lossless") {
      const lossless = variants.filter(variantIsLossless);
      return (lossless.length ? lossless : variants).sort(byQuality)[0];
    }

    if (mode === "data-saver") {
      return variants.slice().sort((a, b) => {
        const aKbps = variantBitrate(a) || 99999;
        const bKbps = variantBitrate(b) || 99999;
        if (aKbps !== bKbps) return aKbps - bKbps;
        return trackQualityRank(b) - trackQualityRank(a);
      })[0];
    }

    if (mode === "balanced") {
      const lossy = variants.filter((variant) => !variantIsLossless(variant));
      const pool = lossy.length ? lossy : variants;
      return pool.slice().sort((a, b) => (
        balancedQualityScore(b) - balancedQualityScore(a) || trackQualityRank(b) - trackQualityRank(a)
      ))[0];
    }

    return variants.slice().sort(byQuality)[0];
  }

  function streamUrlFor(track) {
    const variant = streamVariantFor(track) || track;
    return `/api/stream/${encodeURIComponent(variant.id || track.id)}`;
  }

  window.streamUrlFor = streamUrlFor;

  // HEAD probes let the audio error handler show the server's reason even
  // though HTMLMediaElement error events do not carry a fetch Response.
  // A HEAD response has no body, so one bounded Range GET reads the server's
  // error text for setup failures. Neither probe can see quota settlement or
  // transfer failures that happen after playback begins; the GET is limited to
  // one byte and aborted after headers, so it downloads no meaningful audio.
  let currentStreamSrc = "";
  let streamProbe = Promise.resolve(null);

  async function probeStream(src, size) {
    const fallback = "Playback failed for this track. Verify connection or format.";
    async function failureMessage(res) {
      let statusRes = res;
      const initial = await responseErrorMessage(res, "");
      let detail = initial && !initial.startsWith("Request failed.") ? initial : "";
      // A HEAD response cannot carry an error body. Retry as a bounded Range
      // GET so the server's reason is shown instead of only its HTTP status.
      if (!detail) {
        try {
          const retryController = new AbortController();
          const retryTimer = setTimeout(() => retryController.abort(), 2000);
          try {
            const retry = await fetch(src, {
              headers: { Range: "bytes=0-0" },
              credentials: "same-origin",
              signal: retryController.signal,
            });
            if (!retry.ok) {
              statusRes = retry;
              const retryDetail = await responseErrorMessage(retry, "");
              if (retryDetail && !retryDetail.startsWith("Request failed.")) detail = retryDetail;
            }
          } catch (_) {}
          finally {
            clearTimeout(retryTimer);
            retryController.abort();
          }
        } catch (_) {}
      }
      const reason = detail || `HTTP ${statusRes.status}`;
      return `${fallback} Server reason: ${reason}`;
    }
    try {
      const head = await fetch(src, { method: "HEAD", credentials: "same-origin" });
      if (!head.ok) return await failureMessage(head);
      // Only probe when the size is known: without it the server ignores Range
      // and reserves a 32 MB upper bound for an unknown-length stream.
      if (!(Number(size) > 0)) return null;
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), 2000);
      try {
        const res = await fetch(src, {
          headers: { Range: "bytes=0-0" },
          credentials: "same-origin",
          signal: controller.signal,
        });
        if (!res.ok) return await failureMessage(res);
        controller.abort();
      } catch (_) {}
      finally { clearTimeout(timer); }
    } catch (_) {}
    return null;
  }

  let activePendingSeekHandler = null;
  function clearPendingSeekHandler() {
    if (activePendingSeekHandler) {
      audio.removeEventListener("loadedmetadata", activePendingSeekHandler);
      activePendingSeekHandler = null;
    }
  }

  window.applyStreamQuality = function(mode) {
    const modes = window.STREAM_QUALITY_MODES || ["auto", "balanced", "data-saver", "lossless"];
    if (!modes.includes(mode)) return;
    const track = queue[currentIndex];
    if (!track || !audio.src) return;

    const nextSrc = streamUrlFor(track);
    if (nextSrc === currentStreamSrc) {
      updateTrackUI(track);
      return;
    }

    const wasPlaying = !audio.paused;
    const position = audio.currentTime;
    clearPendingSeekHandler();
    activePendingSeekHandler = () => {
      activePendingSeekHandler = null;
      try { audio.currentTime = Math.min(position, audio.duration || position); } catch (_) {}
    };
    audio.addEventListener("loadedmetadata", activePendingSeekHandler, { once: true });
    currentStreamSrc = nextSrc;
    audio.src = currentStreamSrc;
    streamProbe = probeStream(currentStreamSrc, track.size);
    updateTrackUI(track);
    if (wasPlaying) {
      audio.play().catch(() => {
        Promise.resolve(streamProbe).then((reason) => {
          if (reason && (audio.currentSrc || audio.src) === currentStreamSrc) showToast(reason, "error");
        });
      });
    }
  };

  document.addEventListener("tgmusic-quality-change", (event) => {
    window.applyStreamQuality(event.detail);
  });

  document.addEventListener("tgmusic-profile-preference-change", (event) => {
    const detail = event.detail || {};
    if (detail.key === "replay_gain") {
      replayGainEnabled = Boolean(detail.value);
      updateEffectiveVolume(queue[currentIndex]);
    } else if (detail.key === "autoplay") {
      autoplayNext = Boolean(detail.value);
    } else if (detail.key === "volume" && typeof window.applyVolume === "function") {
      const value = Number(detail.value);
      if (Number.isFinite(value)) window.applyVolume(value, { sync: false });
    } else if (detail.key === "lyrics_default" && typeof window.toggleNowPlayingLyrics === "function") {
      window.toggleNowPlayingLyrics(detail.value === "lyrics", { sync: false });
    }
  });

  window.addEventListener("storage", (event) => {
    if (event.key === window.streamQualityStorageKey() && event.newValue) {
      if (typeof window.updateStreamQualitySelection === "function") {
        window.updateStreamQualitySelection();
      }
      window.applyStreamQuality(event.newValue);
    }
  });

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
  let replayGainEnabled = typeof window.getProfilePreference === "function"
    ? Boolean(window.getProfilePreference("replay_gain", true))
    : true;
  let autoplayNext = typeof window.getProfilePreference === "function"
    ? Boolean(window.getProfilePreference("autoplay", true))
    : true;
  let npShowingLyrics = typeof window.getProfilePreference === "function"
    ? window.getProfilePreference("lyrics_default", "artwork") !== "artwork"
    : false;
  let currentStarredIds = new Set();
  let currentStarredAlbumIds = new Set();
  let currentStarredArtistIds = new Set();
  let userPlaylists = [];
  let lyricsAbortController = null;
  let libraryAbortController = null;
  let libraryFetchSeq = 0;
  let activeLibraryFormat = "all";

  // Waveform state
  let waveformBars = [];
  const TOTAL_BARS = 65;

  function fmtTime(sec) {
    if (!sec || isNaN(sec)) return "0:00";
    const m = Math.floor(sec / 60);
    const s = Math.floor(sec % 60);
    return `${m}:${s < 10 ? "0" : ""}${s}`;
  }

  // --- Shared UI helpers (one playback state, many responsive surfaces) ---
  let isSeeking = false;

  function updatePlayIcons(playing) {
    document.querySelectorAll(".js-play-icon").forEach((icon) => {
      icon.classList.toggle("fa-play", !playing);
      icon.classList.toggle("fa-pause", playing);
      icon.classList.toggle("ml-0.5", !playing);
      icon.classList.toggle("ml-0", playing);
    });
  }

  function updateProgressUI(overrideSec) {
    const track = currentIndex >= 0 ? queue[currentIndex] : null;
    const duration = audio.duration && !isNaN(audio.duration)
      ? audio.duration
      : (track && track.duration) || 0;
    const current = overrideSec !== undefined && overrideSec !== null
      ? overrideSec
      : (audio.currentTime || 0);

    if (timeCurrent) timeCurrent.textContent = fmtTime(current);
    if (timeTotal) timeTotal.textContent = fmtTime(duration);
    if (mobileUI.npTimeCurrent) mobileUI.npTimeCurrent.textContent = fmtTime(current);
    if (mobileUI.npTimeTotal) mobileUI.npTimeTotal.textContent = fmtTime(duration);
    if (desktopUI.timeCurrent) desktopUI.timeCurrent.textContent = fmtTime(current);
    if (desktopUI.timeTotal) desktopUI.timeTotal.textContent = fmtTime(duration);

    const pct = duration > 0 ? Math.min(100, (current / duration) * 100) : 0;
    if (mobileUI.miniProgress) mobileUI.miniProgress.style.width = `${pct}%`;
    [mobileUI.npSeek, desktopUI.seek].forEach((slider) => {
      if (!slider) return;
      slider.max = String(Math.floor(duration) || 0);
      if (!isSeeking) slider.value = String(Math.floor(current) || 0);
    });
  }

  function updateVolumeIcon(value) {
    document.querySelectorAll(".js-volume-icon").forEach((icon) => {
      icon.classList.remove("fa-volume-high", "fa-volume-low", "fa-volume-xmark");
      icon.classList.add(value === 0 ? "fa-volume-xmark" : (value < 0.5 ? "fa-volume-low" : "fa-volume-high"));
    });
  }

  function updateTrackUI(t) {
    const coverUrl = `/rest/getCoverArt?id=${encodeURIComponent(t.id)}`;
    const artist = t.artist_name || "Unknown Artist";

    if (dockTitle) dockTitle.textContent = t.title;
    if (dockArtist) dockArtist.textContent = artist;
    if (dockThumb) dockThumb.src = coverUrl;

    if (mobileUI.miniThumb) mobileUI.miniThumb.src = coverUrl;
    if (mobileUI.miniTitle) mobileUI.miniTitle.textContent = t.title;
    if (mobileUI.miniArtist) mobileUI.miniArtist.textContent = artist;
    if (mobileUI.npCover) mobileUI.npCover.src = coverUrl;
    if (mobileUI.npTitle) mobileUI.npTitle.textContent = t.title;
    if (mobileUI.npArtist) mobileUI.npArtist.textContent = artist;
    if (desktopUI.cover) desktopUI.cover.src = coverUrl;
    if (desktopUI.title) desktopUI.title.textContent = t.title;
    if (desktopUI.artist) desktopUI.artist.textContent = artist;

    const streamVariant = streamVariantFor(t);
    const streamSuffix = (streamVariant.suffix || t.suffix || "FLAC").toUpperCase();
    const streamLabel = streamVariant.quality_label || streamSuffix;
    document.querySelectorAll(".js-format-badge").forEach((el) => {
      el.textContent = streamSuffix;
      el.title = streamLabel;
    });
    if (formatBadge) {
      formatBadge.textContent = streamSuffix;
      formatBadge.title = streamLabel;
    }
    updateProgressUI(0);
  }

  function syncShuffleRepeatUI() {
    document.querySelectorAll(".js-shuffle-btn").forEach((btn) => btn.classList.toggle("is-active", isShuffle));
    document.querySelectorAll(".js-repeat-btn").forEach((btn) => btn.classList.toggle("is-active", isRepeat));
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
    if (replayGainEnabled && track && track.replaygain_track_gain != null) {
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
      let persistedIndex = currentIndex;
      if (queue && queue.length) {
        const maxSaved = 150;
        let start = 0;
        if (queue.length > maxSaved && currentIndex >= maxSaved) {
          start = Math.min(queue.length - maxSaved, Math.max(0, currentIndex - 50));
          persistedIndex = currentIndex - start;
        }
        localStorage.setItem(STORAGE_KEY_QUEUE, JSON.stringify(queue.slice(start, start + maxSaved)));
      }
      localStorage.setItem(STORAGE_KEY_INDEX, String(persistedIndex));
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

  async function restorePlayerState() {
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
          updateVolumeIcon(v);
        }
      }

      let parsedQueue = [];
      if (savedQueue) {
        try {
          parsedQueue = JSON.parse(savedQueue) || [];
        } catch (_) {
          parsedQueue = [];
        }
      }
      if (!parsedQueue.length && savedTrack) {
        try {
          const t = JSON.parse(savedTrack);
          if (t && t.id) parsedQueue = [t];
        } catch (_) {}
      }

      const savedIndex = savedIdx !== null ? parseInt(savedIdx, 10) : 0;
      let activeTrack = savedIndex >= 0 && savedIndex < parsedQueue.length
        ? parsedQueue[savedIndex]
        : null;

      // Queues saved before canonical tracking need a one-time server-side upgrade.
      if (parsedQueue.some((t) => t && t.id && !t.canonical_id)) {
        try {
          const ids = parsedQueue.map((t) => t && t.id).filter(Boolean);
          const res = await fetch(`/api/resolve-tracks?ids=${encodeURIComponent(ids.join(","))}`);
          if (!res.ok) {
            showToast(await responseErrorMessage(res, "Could not upgrade the saved queue."), "error");
          } else {
            const resolvedMap = new Map(
              (await res.json()).map((item) => [item.requested_id, item.track])
            );
            parsedQueue = parsedQueue.map((t, i) => {
              const resolved = t && resolvedMap.get(t.id);
              if (i === savedIndex && resolved) activeTrack = resolved;
              return resolved || t;
            });
          }
        } catch (e) {
          console.debug("Resolve saved tracks error:", e);
          showToast("Could not upgrade the saved queue: " + e, "error");
        }
      }

      queue = uniqueTracks(parsedQueue);
      let idx = activeTrack
        ? queue.findIndex((t) => sameTrack(t, activeTrack))
        : savedIndex;
      if (idx < 0) idx = 0;

      if (queue.length > 0 && idx >= 0 && idx < queue.length) {
        // Restore last played track into player dock without autoplaying
        window.setTrack(idx, false);

        if (savedPos) {
          const pos = parseFloat(savedPos);
          if (!isNaN(pos) && pos > 0) {
            const applySavedPos = () => {
              activePendingSeekHandler = null;
              try {
                audio.currentTime = audio.duration ? Math.min(pos, audio.duration) : pos;
              } catch (_) {}
              updateProgressUI();
              drawWaveform();
            };
            if (audio.readyState >= 1) {
              applySavedPos();
            } else {
              clearPendingSeekHandler();
              activePendingSeekHandler = applySavedPos;
              audio.addEventListener("loadedmetadata", activePendingSeekHandler, { once: true });
              if (timeCurrent) timeCurrent.textContent = fmtTime(pos);
            }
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
      if (audio.duration) seekToSeconds(pos * audio.duration);
    });
  }

  // --- Set Track & Playback ---
  window.setTrack = function(idx, autoPlay = true) {
    if (idx < 0 || idx >= queue.length) return;
    clearPendingSeekHandler();
    currentIndex = idx;
    const t = queue[currentIndex];

    // Native ReplayGain volume adjustment
    updateEffectiveVolume(t);

    // Direct stream endpoint, using the quality variant chosen by this browser.
    currentStreamSrc = streamUrlFor(t);
    audio.src = currentStreamSrc;
    streamProbe = probeStream(currentStreamSrc, t.size);
    const coverUrl = `/rest/getCoverArt?id=${encodeURIComponent(t.id)}`;
    if (autoPlay) {
      const playPromise = audio.play();
      if (playPromise !== undefined) {
        playPromise.catch((e) => {
          console.warn("Autoplay notice:", e);
          Promise.resolve(streamProbe).then((reason) => {
            if (reason && (audio.currentSrc || audio.src) === currentStreamSrc) showToast(reason, "error");
          });
        });
      }
    }

    waveformBars = generateWaveformProfile(t.id);
    drawWaveform();

    // Update every player surface (desktop dock, mini player, full-screen player)
    updateTrackUI(t);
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
    const unique = uniqueTracks(tracks);
    const start = unique[Math.min(startIndex, unique.length - 1)];
    queue = unique;
    const resolvedIndex = start ? queue.findIndex((t) => sameTrack(t, start)) : 0;
    renderQueue();
    window.setTrack(Math.max(0, resolvedIndex), true);
    savePlayerState();
  };

  // --- Like / Starred Functions ---
  async function loadStarredList() {
    try {
      const res = await fetch("/api/starred");
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load liked songs."), "error");
        return;
      }
      const data = await res.json();
      currentStarredIds = new Set((data.songs || []).map((s) => s.id));
      currentStarredAlbumIds = new Set((data.albums || []).map((a) => a.id));
      currentStarredArtistIds = new Set((data.artists || []).map((ar) => ar.id));
      if (currentIndex >= 0 && queue[currentIndex]) {
        updateLikeButtonState(queue[currentIndex].id);
      }
    } catch (e) {
      console.error("Failed to load starred:", e);
      showToast("Could not load liked songs: " + e, "error");
    }
  }

  function updateLikeButtonState(trackId) {
    const isStarred = currentStarredIds.has(trackId);
    document.querySelectorAll(".js-like-btn").forEach((btn) => {
      btn.classList.toggle("is-starred", isStarred);
      btn.innerHTML = isStarred
        ? '<i class="fa-solid fa-heart text-pink-500"></i>'
        : '<i class="fa-regular fa-heart"></i>';
    });
  }

  window.toggleCurrentStar = async function() {
    if (currentIndex < 0 || !queue[currentIndex]) return;
    const t = queue[currentIndex];
    const isStarred = currentStarredIds.has(t.id);
    try {
      const res = await fetch("/api/starred", {
        method: isStarred ? "DELETE" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ song_id: t.id }),
      });
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not update liked songs."), "error");
        return;
      }
      if (isStarred) currentStarredIds.delete(t.id);
      else currentStarredIds.add(t.id);
      updateLikeButtonState(t.id);
    } catch (e) {
      console.error("Failed to toggle star:", e);
      showToast("Could not update liked songs: " + e, "error");
    }
  };

  // --- Lyrics Loader (one renderer, two surfaces: drawer + full-screen player) ---
  function lyricTargets() {
    return [lyricsContainer, mobileUI.npLyricsContainer, desktopUI.lyricsContainer].filter(Boolean);
  }

  function setLyricsHtml(html) {
    lyricTargets().forEach((el) => { el.innerHTML = html; });
  }

  async function loadTrackLyrics(trackId) {
    if (lyricsAbortController) {
      lyricsAbortController.abort();
    }
    const controller = new AbortController();
    lyricsAbortController = controller;
    currentLyrics = null;
    activeLyricIdx = -1;
    setLyricsHtml('<div class="py-10 text-xs text-zinc-400"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading synchronized lyrics...</div>');
    try {
      const res = await fetch(`/api/tracks/${encodeURIComponent(trackId)}/lyrics`, {
        signal: controller.signal,
      });
      if ((queue[currentIndex] && queue[currentIndex].id) !== trackId) return;
      if (res.ok) {
        const data = await res.json();
        if ((queue[currentIndex] && queue[currentIndex].id) !== trackId) return;
        currentLyrics = normalizeLyrics(data);
        renderLyrics(currentLyrics);
      } else if (res.status === 404) {
        setLyricsHtml('<div class="py-10 text-xs text-zinc-400">No synchronized lyrics found for this track.</div>');
      } else {
        const reason = await responseErrorMessage(res, "Could not fetch lyrics.");
        if ((queue[currentIndex] && queue[currentIndex].id) !== trackId) return;
        setLyricsHtml(`<div class="py-10 text-xs text-rose-400">${escapeHtml(reason)}</div>`);
      }
    } catch (e) {
      if (e && e.name === "AbortError") return;
      if ((queue[currentIndex] && queue[currentIndex].id) !== trackId) return;
      setLyricsHtml('<div class="py-10 text-xs text-rose-400">Could not fetch lyrics.</div>');
      showToast("Could not fetch lyrics: " + e, "error");
    }
  }

  // The API returns OpenSubsonic-style { structured: [{ start(ms), value }] },
  // while older clients used { lines: [{ time(s), text }], plain }.
  function normalizeLyrics(data) {
    const payload = data && typeof data === "object" ? data : {};
    const structured = Array.isArray(payload.structured) ? payload.structured : [];
    const legacyLines = Array.isArray(payload.lines) ? payload.lines : [];
    const usesMillis = structured.length > 0;
    const source = usesMillis ? structured : legacyLines;
    const lines = source.map((item) => {
      const entry = item && typeof item === "object" ? item : {};
      const rawTime = Number(usesMillis ? entry.start : entry.time);
      const safeTime = Number.isFinite(rawTime) && rawTime >= 0 ? rawTime : 0;
      const text = String(entry.value ?? entry.text ?? "♪");
      return { time: usesMillis ? safeTime / 1000 : safeTime, text };
    });
    const plain = typeof payload.plain_lyrics === "string" ? payload.plain_lyrics
      : (typeof payload.plain === "string" ? payload.plain : "");
    return {
      synced: Boolean(payload.synced) || (usesMillis && lines.length > 0),
      lines,
      plain,
    };
  }

  function renderLyrics(lyricsData) {
    const data = normalizeLyrics(lyricsData);
    if (data.synced && data.lines.length) {
      setLyricsHtml(data.lines
        .map((l, idx) => {
          const index = Number(idx);
          const time = Number(l.time);
          return `<div class="lyric-line" data-lyric-index="${index}" onclick="seekToLyric(${time})">${escapeHtml(l.text || "♪")}</div>`;
        })
        .join(""));
    } else if (data.plain) {
      setLyricsHtml(`<div class="whitespace-pre-line text-sm leading-relaxed">${escapeHtml(data.plain)}</div>`);
    } else {
      setLyricsHtml('<div class="py-10 text-xs text-zinc-400">No lyrics available.</div>');
    }
  }

  window.seekToLyric = function(timeSec) {
    const time = Number(timeSec);
    if (audio && Number.isFinite(time) && time >= 0) {
      audio.currentTime = time;
      audio.play().catch(() => {});
    }
  };

  function centerLyricLine(el) {
    if (!el || el.offsetParent === null) return;
    const container = el.closest(".lyrics-scroll");
    if (!container) return;
    const lineTop = el.getBoundingClientRect().top - container.getBoundingClientRect().top + container.scrollTop;
    const target = Math.max(0, lineTop - (container.clientHeight - el.offsetHeight) / 2);
    const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    if (container.scrollTo) container.scrollTo({ top: target, behavior: reduceMotion ? "auto" : "smooth" });
    else container.scrollTop = target;
  }

  function updateActiveLyric(currentTime, force = false) {
    if (!currentLyrics || !currentLyrics.synced || !currentLyrics.lines) return;
    const lines = currentLyrics.lines;
    let found = -1;
    for (let i = 0; i < lines.length; i++) {
      const lineTime = Number(lines[i].time);
      if (Number.isFinite(lineTime) && lineTime <= currentTime) found = i;
      else if (Number.isFinite(lineTime)) break;
    }
    if (found < 0 || (found === activeLyricIdx && !force)) return;

    document.querySelectorAll(".lyric-line.active").forEach((el) => el.classList.remove("active"));
    activeLyricIdx = found;
    document.querySelectorAll(`.lyric-line[data-lyric-index="${activeLyricIdx}"]`).forEach((el) => {
      el.classList.add("active");
      centerLyricLine(el);
    });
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
        ${idx === currentIndex ? '<div class="md:hidden text-[9px] font-bold uppercase tracking-[0.2em] text-purple-300 px-2 pt-1">Now Playing</div>' : ""}
        <div onclick="setTrack(${idx}, true)" class="queue-item p-2 rounded-xl flex items-center space-x-2.5 cursor-pointer hover:bg-zinc-800/60 transition ${idx === currentIndex ? "is-current bg-purple-600/20 border border-purple-500/30 text-purple-300" : "text-zinc-300"}">
          <img src="/rest/getCoverArt?id=${encodeURIComponent(t.id)}" class="w-9 h-9 md:w-8 md:h-8 rounded-lg bg-zinc-800 object-cover shrink-0" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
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
    closeMobileMoreMenu();
    closeTrackMenu();
    const willOpen = drawerQueue.classList.contains("hidden");
    drawerQueue.classList.toggle("hidden");
    drawerQueue.classList.toggle("flex");
    if (drawerViz) {
      drawerViz.classList.add("hidden");
      drawerViz.classList.remove("flex");
    }
    if (willOpen && drawerQueue.classList.contains("flex")) {
      const close = drawerQueue.querySelector(".drawer-close");
      if (close) close.focus({ preventScroll: true });
    }
  };

  window.toggleVisualizerDrawer = function() {
    if (!drawerViz) return;
    closeMobileMoreMenu();
    closeTrackMenu();
    const willOpen = drawerViz.classList.contains("hidden");
    drawerViz.classList.toggle("hidden");
    drawerViz.classList.toggle("flex");
    if (drawerQueue) {
      drawerQueue.classList.add("hidden");
      drawerQueue.classList.remove("flex");
    }
    if (willOpen && drawerViz.classList.contains("flex")) {
      const close = drawerViz.querySelector(".drawer-close");
      if (close) close.focus({ preventScroll: true });
    }
  };

  // --- Dynamic Stage Views ---
  const views = {
    home: document.getElementById("view-home"),
    albums: document.getElementById("view-albums"),
    artists: document.getElementById("view-artists"),
    library: document.getElementById("view-library"),
    detail: document.getElementById("view-detail"),
    playlists: document.getElementById("view-playlists"),
  };

  const SECTION_TITLES = {
    home: "Home",
    search: "Search",
    library: "Library",
    albums: "Albums",
    artists: "Artists",
    detail: "Details",
    playlists: "Playlists",
  };
  let lastStageKey = "home";

  window.switchStageView = function(viewKey, preserveMobileSearch = false) {
    if (!preserveMobileSearch) closeMobileSearch(false);
    closeMobileMoreMenu();
    closeTrackMenu();

    // "search" reuses the library view, exactly as the original player did.
    const displayKey = viewKey === "search" ? "library" : viewKey;
    Object.keys(views).forEach((k) => {
      if (views[k]) views[k].classList.add("hidden");
    });
    if (views[displayKey]) views[displayKey].classList.remove("hidden");

    // Nav highlight without replacing className (keeps responsive rail classes intact)
    const activeClasses = ["bg-zinc-900", "border-zinc-800", "text-white"];
    const idleClasses = ["text-zinc-400", "hover:text-white", "hover:bg-zinc-900/60"];
    ["home", "search", "library", "albums", "artists"].forEach((nav) => {
      const btn = document.getElementById(`nav-btn-${nav}`);
      if (!btn) return;
      btn.classList.remove(...activeClasses, ...idleClasses);
      btn.classList.add(...(nav === viewKey ? activeClasses : idleClasses));
    });

    ["home", "search", "library", "playlists"].forEach((nav) => {
      const btn = document.getElementById(`mobile-nav-${nav}`);
      if (!btn) return;
      const active = nav === viewKey;
      btn.classList.toggle("active", active);
      btn.classList.toggle("text-purple-400", active);
      btn.classList.toggle("text-zinc-500", !active);
    });

    if (mobileUI.sectionTitle) mobileUI.sectionTitle.textContent = SECTION_TITLES[viewKey] || "Music";
    if (viewKey !== "detail") lastStageKey = viewKey;

    if (viewKey === "albums") loadAllAlbums();
    if (viewKey === "artists") loadAllArtists();
    if (viewKey === "library" || viewKey === "search") loadAllTracks();
    if (viewKey === "playlists") loadUserPlaylists();
    if (viewKey === "search") {
      const searchBox = document.getElementById("stage-search-input");
      if (searchBox) {
        searchBox.focus({ preventScroll: true });
        searchBox.select();
      }
    }
    const stageContent = document.getElementById("stage-content");
    if (stageContent) stageContent.scrollTop = 0;
  };

  window.goBackFromDetail = function() {
    switchStageView(lastStageKey || "home");
  };

  // --- Mobile panels & contextual actions (no playback state of their own) ---
  window.openNowPlaying = function() {
    if (!mobileUI.npScreen) return;
    closeMobileMoreMenu();
    closeTrackMenu();
    mobileUI.npScreen.classList.remove("hidden");
    mobileUI.npScreen.classList.add("flex");
    updateProgressUI();
    if (npShowingLyrics) updateActiveLyric(audio.currentTime || 0, true);
    const close = mobileUI.npScreen.querySelector('[aria-label="Close now playing"]');
    if (close) close.focus({ preventScroll: true });
  };

  window.toggleNowPlayingLyrics = function(force, options = {}) {
    const show = typeof force === "boolean" ? force : !npShowingLyrics;
    npShowingLyrics = show;
    if (options.sync !== false && typeof window.setProfilePreference === "function") {
      window.setProfilePreference("lyrics_default", show ? "lyrics" : "artwork");
    }
    nowPlayingSurfaces.forEach((surface) => {
      if (surface.artwork) surface.artwork.classList.toggle("hidden", show);
      if (surface.lyrics) {
        surface.lyrics.classList.toggle("hidden", !show);
        surface.lyrics.classList.toggle("flex", show);
      }
      [
        [surface.artworkTab, !show],
        [surface.lyricsTab, show],
      ].forEach(([button, active]) => {
        if (!button) return;
        button.classList.toggle("is-active", active);
        button.setAttribute("aria-pressed", String(active));
      });
    });
    if (show) updateActiveLyric(audio.currentTime || 0, true);
  };

  window.closeNowPlaying = function() {
    if (!mobileUI.npScreen) return;
    mobileUI.npScreen.classList.add("hidden");
    mobileUI.npScreen.classList.remove("flex");
  };

  window.openDesktopNowPlaying = function() {
    if (!desktopUI.screen) return;
    closeTrackMenu();
    closeMobileMoreMenu();
    if (drawerQueue && !drawerQueue.classList.contains("hidden")) toggleQueueDrawer();
    if (drawerViz && !drawerViz.classList.contains("hidden")) toggleVisualizerDrawer();
    desktopUI.screen.classList.add("is-open");
    desktopUI.screen.setAttribute("aria-hidden", "false");
    updateProgressUI();
    if (npShowingLyrics) updateActiveLyric(audio.currentTime || 0, true);
    const close = desktopUI.screen.querySelector('[aria-label="Close full screen player"]');
    if (close) close.focus({ preventScroll: true });
  };

  window.closeDesktopNowPlaying = function() {
    if (!desktopUI.screen) return;
    desktopUI.screen.classList.remove("is-open");
    desktopUI.screen.setAttribute("aria-hidden", "true");
  };

  window.openMobileSearch = function() {
    if (!mobileUI.searchWrap) return;
    closeMobileMoreMenu();
    switchStageView("search");
    mobileUI.searchWrap.classList.remove("hidden");
    mobileUI.searchWrap.classList.add("flex");
    if (mobileUI.topbarTitle) mobileUI.topbarTitle.classList.add("hidden");
    if (mobileUI.topbarActions) mobileUI.topbarActions.classList.add("hidden");
    const input = document.getElementById("stage-search-input");
    if (input) {
      input.focus({ preventScroll: true });
      input.select();
    }
  };

  window.closeMobileSearch = function(returnToHome = true) {
    if (!mobileUI.searchWrap) return;
    mobileUI.searchWrap.classList.add("hidden");
    mobileUI.searchWrap.classList.remove("flex");
    if (mobileUI.topbarTitle) mobileUI.topbarTitle.classList.remove("hidden");
    if (mobileUI.topbarActions) mobileUI.topbarActions.classList.remove("hidden");
    const input = document.getElementById("stage-search-input");
    if (input && document.activeElement === input) input.blur();
    if (returnToHome && input && !input.value.trim()) switchStageView("home");
  };

  window.toggleMobileMoreMenu = function(e) {
    if (e) e.stopPropagation();
    if (!mobileUI.moreMenu) return;
    const willOpen = mobileUI.moreMenu.classList.contains("hidden");
    mobileUI.moreMenu.classList.toggle("hidden");
    mobileUI.moreMenu.classList.toggle("flex");
    if (mobileUI.moreBtn) mobileUI.moreBtn.setAttribute("aria-expanded", String(willOpen));
  };

  window.closeMobileMoreMenu = function() {
    if (!mobileUI.moreMenu) return;
    mobileUI.moreMenu.classList.add("hidden");
    mobileUI.moreMenu.classList.remove("flex");
    if (mobileUI.moreBtn) mobileUI.moreBtn.setAttribute("aria-expanded", "false");
  };

  function resolveTrackList(list) {
    if (Array.isArray(list)) return list;
    if (typeof list === "string") {
      return window[list] || (list === "fullLibrary" ? window.fullLibrary : null);
    }
    return null;
  }

  let trackMenuContext = null;

  window.openTrackMenu = function(listName, index) {
    const list = resolveTrackList(listName);
    if (!list || index < 0 || index >= list.length) return;
    trackMenuContext = { listName: String(listName), index, track: list[index] };
    if (mobileUI.trackMenuTitle) mobileUI.trackMenuTitle.textContent = list[index].title || "Track options";
    if (mobileUI.trackMenu) {
      mobileUI.trackMenu.classList.remove("hidden");
      mobileUI.trackMenu.classList.add("flex");
    }
  };

  window.closeTrackMenu = function(e) {
    if (e && e.target && e.target.id !== "mobile-track-menu") return;
    if (!mobileUI.trackMenu) return;
    mobileUI.trackMenu.classList.add("hidden");
    mobileUI.trackMenu.classList.remove("flex");
    trackMenuContext = null;
  };

  window.playNextTrack = function(track) {
    if (!track) return;
    const existing = queue.findIndex((t) => sameTrack(t, track));
    if (existing !== -1) {
      if (existing === currentIndex + 1) return;
      queue.splice(existing, 1);
      if (existing <= currentIndex) currentIndex--;
    }
    const insertAt = currentIndex >= 0 ? currentIndex + 1 : queue.length;
    queue.splice(insertAt, 0, track);
    renderQueue();
    savePlayerState();
    showToast("Added to play next");
  };

  window.trackMenuAction = function(action) {
    if (!trackMenuContext) return;
    const { track, listName, index } = trackMenuContext;
    closeTrackMenu();
    if (action === "play") window.setTrackFromList(listName, index);
    else if (action === "next") window.playNextTrack(track);
    else if (action === "queue") window.addTrackToQueue(track);
    else if (action === "album" && track.album_id) window.openAlbumDetail(track.album_id);
    else if (action === "album") showToast("Album information is unavailable for this track.");
  };

  function mobileTrackRow(t, idx, listName) {
    const isCurrent = currentIndex >= 0 && queue[currentIndex] && queue[currentIndex].id === t.id;
    return `
      <div class="mobile-track-row${isCurrent ? " is-playing" : ""}" role="button" tabindex="0" onclick="setTrackFromList('${listName}', ${idx})" onkeydown="if(event.key==='Enter'){event.preventDefault();setTrackFromList('${listName}',${idx})}">
        <img src="/rest/getCoverArt?id=${encodeURIComponent(t.id)}" class="mobile-track-art" alt="" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
        <div class="min-w-0 flex-1">
          <div class="text-xs font-bold text-white truncate">${escapeHtml(t.title)}</div>
          <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(t.artist_name || "Unknown")}</div>
        </div>
        <span class="text-[11px] font-mono text-zinc-500 shrink-0">${fmtTime(t.duration)}</span>
        <button type="button" class="mobile-track-more" onclick="event.stopPropagation(); openTrackMenu('${listName}', ${idx})" aria-label="More options for ${escapeHtml(t.title)}">
          <i class="fa-solid fa-ellipsis-vertical"></i>
        </button>
      </div>`;
  }

  function renderMobileTrackList(containerId, tracks, listName) {
    const container = document.getElementById(containerId);
    if (!container) return;
    if (!tracks || !tracks.length) {
      container.innerHTML = '<div class="py-10 text-center text-xs text-zinc-500">No tracks match your query.</div>';
      return;
    }
    container.innerHTML = tracks.map((t, idx) => mobileTrackRow(t, idx, listName)).join("");
  }

  // --- Home Feed Loader ---
  async function loadHomeFeed() {
    try {
      const res = await fetch("/api/home");
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load the home feed."), "error");
        return;
      }
      const data = await res.json();
      data.recently_added = uniqueTracks(data.recently_added || []);
      data.top_tracks = uniqueTracks(data.top_tracks || []);
      data.flac_showcase = uniqueTracks(data.flac_showcase || []);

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
            <img src="/rest/getCoverArt?id=${encodeURIComponent(alb.id)}" class="w-11 h-11 sm:w-12 sm:h-12 rounded-lg bg-zinc-800 object-cover shrink-0 shadow" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
            <div class="truncate flex-1 min-w-0">
              <div class="text-xs font-bold text-white truncate">${escapeHtml(alb.title)}</div>
              <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(alb.artist_name || "")}</div>
            </div>
            <button onclick="event.stopPropagation(); playAlbumDirect('${alb.id}')" class="play-overlay-btn w-11 h-11 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110 shrink-0" aria-label="Play album">
              <i class="fa-solid fa-play ml-0.5 text-xs"></i>
            </button>
          </div>
        `).join("");
      }

      // Smart mixes
      try {
        const mixRes = await fetch('/api/discover');
        if (mixRes.ok) {
          const mixData = await mixRes.json();
          const mixes = (mixData.mixes || []).filter(m => (m.song_count || 0) > 0 || String(m.id||'').startsWith('smart-'));
          const mixGrid = document.getElementById('home-mixes-grid');
          if (mixGrid) {
            const icons = {
              'smart-on-repeat': 'fa-repeat text-emerald-400',
              'smart-your-top': 'fa-chart-line text-purple-400',
              'smart-recently-played': 'fa-clock-rotate-left text-blue-400',
              'smart-recently-added': 'fa-sparkles text-cyan-400',
              'smart-top-played': 'fa-fire text-amber-400',
              'smart-never-played': 'fa-compass text-rose-400',
              'smart-new-this-week': 'fa-calendar-week text-lime-400',
              'smart-throwback': 'fa-hourglass-half text-orange-400',
              'smart-random-100': 'fa-shuffle text-fuchsia-400',
            };
            mixGrid.innerHTML = mixes.slice(0, 10).map((m) => {
              const icon = icons[m.id] || 'fa-music text-purple-400';
              return `
              <div data-smart-id="${escapeHtml(m.id)}" class="js-smart-mix-card glass-card p-3 rounded-2xl cursor-pointer group space-y-3">
                <div class="relative rounded-xl overflow-hidden aspect-square bg-gradient-to-br from-zinc-800 to-zinc-900 flex items-center justify-center">
                  <i class="fa-solid ${icon} text-3xl"></i>
                  <button type="button" data-smart-id="${escapeHtml(m.id)}" class="js-smart-mix-play play-overlay-btn absolute bottom-2 right-2 w-11 h-11 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110" aria-label="Open mix">
                    <i class="fa-solid fa-play ml-0.5 text-sm"></i>
                  </button>
                </div>
                <div class="space-y-0.5 truncate">
                  <div class="text-xs font-bold text-white truncate">${escapeHtml(m.name)}</div>
                  <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(m.comment || (m.song_count ? m.song_count + ' tracks' : 'Auto mix'))}</div>
                </div>
              </div>`;
            }).join('') || '<div class="text-xs text-zinc-500">No mixes yet — play some music first.</div>';
            mixGrid.querySelectorAll('.js-smart-mix-card').forEach((card) => {
              card.addEventListener('click', () => loadSmartPlaylist(card.getAttribute('data-smart-id')));
            });
            mixGrid.querySelectorAll('.js-smart-mix-play').forEach((btn) => {
              btn.addEventListener('click', (event) => {
                event.stopPropagation();
                loadSmartPlaylist(btn.getAttribute('data-smart-id'));
              });
            });
          }
        }
      } catch (e) { console.warn('Discover load failed', e); }

      // Recently Added Carousel
      const recentCarousel = document.getElementById("home-recent-carousel");
      if (recentCarousel && data.recently_added) {
        recentCarousel.innerHTML = data.recently_added.map((t, idx) => `
          <div onclick="setTrackFromList(dataRecentlyAdded, ${idx})" class="glass-card p-2 sm:p-3 rounded-2xl cursor-pointer group space-y-2">
            <div class="relative rounded-xl overflow-hidden aspect-square bg-zinc-800">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(t.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
              <button onclick="event.stopPropagation(); setTrackFromList(dataRecentlyAdded, ${idx})" class="play-overlay-btn absolute bottom-2 right-2 w-11 h-11 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110" aria-label="Play track">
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
          <div onclick="openAlbumDetail('${alb.id}')" class="glass-card p-2 sm:p-3 rounded-2xl cursor-pointer group space-y-2">
            <div class="relative rounded-xl overflow-hidden aspect-square bg-zinc-800">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(alb.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
              <button onclick="event.stopPropagation(); playAlbumDirect('${alb.id}')" class="play-overlay-btn absolute bottom-2 right-2 w-11 h-11 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110" aria-label="Play album">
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
          <div onclick="openArtistDetail('${art.id}')" class="glass-card p-2 sm:p-3 rounded-2xl cursor-pointer group text-center space-y-2">
            <div class="w-16 h-16 sm:w-24 sm:h-24 mx-auto rounded-full overflow-hidden bg-zinc-800 border-2 border-zinc-700/60 shadow-lg">
              <img src="/rest/getCoverArt?id=${encodeURIComponent(art.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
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
      const topTracksList = data.top_tracks.length ? data.top_tracks : data.flac_showcase;
      if (topTracksContainer && topTracksList.length > 0) {
        window.dataTopTracks = topTracksList;
        topTracksContainer.innerHTML = `
          <table class="hidden md:table w-full text-left text-xs text-zinc-400">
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
          <div class="md:hidden divide-y divide-zinc-800/40">
            ${topTracksList.map((t, idx) => mobileTrackRow(t, idx, "dataTopTracks")).join("")}
          </div>
        `;
      } else if (topTracksContainer && topTracksList.length === 0) {
        const sec = document.getElementById("section-top-tracks");
        if (sec) sec.classList.add("hidden");
      }
    } catch (e) {
      console.error("Home feed error:", e);
      showToast("Could not load the home feed: " + e, "error");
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
    const unique = uniqueTracks(list);
    const clickedIndex = Math.max(0, unique.findIndex((t) => sameTrack(t, clickedTrack)));

    // If clicking on the exact song currently active in the player:
    if (currentIndex >= 0 && queue[currentIndex] && sameTrack(queue[currentIndex], clickedTrack)) {
      if (audio.paused) {
        audio.play().catch((e) => console.warn("Play error:", e));
      } else {
        audio.pause();
      }
      return;
    }

    // If clicked song is already in the current queue, jump to it without duplicating!
    const existingQueueIdx = queue.findIndex((t) => sameTrack(t, clickedTrack));
    if (existingQueueIdx !== -1) {
      window.setTrack(existingQueueIdx, true);
      return;
    }

    // Otherwise, replace queue with the deduplicated list and play
    queue = unique;
    renderQueue();
    window.setTrack(clickedIndex, true);
    savePlayerState();
  };

  window.playSingleTrack = function(track) {
    if (!track) return;
    if (currentIndex >= 0 && queue[currentIndex] && sameTrack(queue[currentIndex], track)) {
      if (audio.paused) audio.play().catch(() => {});
      else audio.pause();
      return;
    }
    const existingIdx = queue.findIndex((t) => sameTrack(t, track));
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
    const existingIdx = queue.findIndex((t) => sameTrack(t, track));
    if (existingIdx !== -1) {
      return;
    }
    queue.push(track);
    renderQueue();
    savePlayerState();
  };

  function wireDetailStarButton(kind, itemId) {
    const btn = document.getElementById("detail-star-btn");
    if (!btn) return;
    if (!kind || !itemId) {
      btn.classList.add("hidden");
      btn.onclick = null;
      return;
    }
    btn.classList.remove("hidden");
    const store = kind === "album" ? currentStarredAlbumIds : currentStarredArtistIds;
    const render = () => {
      const starred = store.has(itemId);
      btn.classList.toggle("is-starred", starred);
      btn.innerHTML = starred
        ? '<i class="fa-solid fa-heart text-pink-500 text-sm"></i>'
        : '<i class="fa-regular fa-heart text-sm"></i>';
    };
    render();
    btn.onclick = async () => {
      const starred = store.has(itemId);
      const body = kind === "album" ? { album_id: itemId } : { artist_id: itemId };
      try {
        const res = await fetch("/api/starred", {
          method: starred ? "DELETE" : "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        });
        if (!res.ok) {
          showToast(await responseErrorMessage(res, "Could not update favourites."), "error");
          return;
        }
        if (starred) store.delete(itemId);
        else store.add(itemId);
        render();
      } catch (e) {
        showToast("Could not update favourites: " + e, "error");
      }
    };
  }

  // --- Detail Views: Album, Artist, Playlist ---
  window.openAlbumDetail = async function(albumId) {
    try {
      const res = await fetch(`/api/tracks?album_id=${encodeURIComponent(albumId)}`);
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load album details."), "error");
        return;
      }
      const tracks = uniqueTracks(await res.json());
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
          <td class="py-3 px-4 font-semibold text-white truncate">${escapeHtml(t.title)}</td>
          <td class="py-3 px-4 text-zinc-300 truncate">${escapeHtml(t.artist_name || artName)}</td>
          <td class="py-3 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase bg-zinc-800 text-zinc-400">${escapeHtml(t.suffix || "mp3")}</span></td>
          <td class="py-3 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
          <td class="py-3 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
        </tr>
      `).join("");

      window.currentDetailTracks = tracks;
      renderMobileTrackList("detail-tracks-mobile", tracks, "currentDetailTracks");
      document.getElementById("detail-play-all-btn").onclick = () => window.playTrackList(tracks, 0);
      wireDetailStarButton("album", albumId);

      switchStageView("detail");
    } catch (e) {
      console.error("Open album error:", e);
      showToast("Could not load album details: " + e, "error");
    }
  };

  window.playAlbumDirect = async function(albumId) {
    try {
      const res = await fetch(`/api/tracks?album_id=${encodeURIComponent(albumId)}`);
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not play this album."), "error");
        return;
      }
      const tracks = uniqueTracks(await res.json());
      if (tracks.length) window.playTrackList(tracks, 0);
    } catch (e) {
      console.error("Play album direct error:", e);
      showToast("Could not play this album: " + e, "error");
    }
  };

  window.openArtistDetail = async function(artistId) {
    try {
      const [artRes, albRes] = await Promise.all([
        fetch(`/api/artists/${encodeURIComponent(artistId)}/info`),
        fetch(`/api/albums?artist_id=${encodeURIComponent(artistId)}`),
      ]);
      if (!artRes.ok) showToast(await responseErrorMessage(artRes, "Could not load artist details."), "error");
      if (!albRes.ok) showToast(await responseErrorMessage(albRes, "Could not load albums for this artist."), "error");
      const artData = artRes.ok ? await artRes.json() : {};
      const albums = albRes.ok ? await albRes.json() : [];

      const artName = (artData.artist && artData.artist.name) || "Artist";
      document.getElementById("detail-cover").src = `/rest/getCoverArt?id=${encodeURIComponent(artistId)}`;
      document.getElementById("detail-type-tag").textContent = "ARTIST";
      document.getElementById("detail-title").textContent = artName;
      document.getElementById("detail-meta").textContent = `${albums.length} releases in library`;

      // Fetch tracks by this artist
      const tracksRes = await fetch(`/api/tracks?q=${encodeURIComponent(artName)}&limit=100`);
      if (!tracksRes.ok) showToast(await responseErrorMessage(tracksRes, "Could not load tracks for this artist."), "error");
      const tracks = tracksRes.ok ? await tracksRes.json() : [];

      const tbody = document.getElementById("detail-tracks-body");
      tbody.innerHTML = tracks.map((t, idx) => `
        <tr onclick="setTrackFromList(currentDetailTracks, ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
          <td class="py-3 px-4 text-center font-mono text-zinc-500">${idx + 1}</td>
          <td class="py-3 px-4 font-semibold text-white truncate">${escapeHtml(t.title)}</td>
          <td class="py-3 px-4 text-zinc-300 truncate">${escapeHtml(t.album_name || "Singles")}</td>
          <td class="py-3 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase bg-zinc-800 text-zinc-400">${escapeHtml(t.suffix || "mp3")}</span></td>
          <td class="py-3 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
          <td class="py-3 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
        </tr>
      `).join("");

      window.currentDetailTracks = tracks;
      renderMobileTrackList("detail-tracks-mobile", tracks, "currentDetailTracks");
      document.getElementById("detail-play-all-btn").onclick = () => window.playTrackList(tracks, 0);
      wireDetailStarButton("artist", artistId);

      switchStageView("detail");
    } catch (e) {
      console.error("Open artist error:", e);
      showToast("Could not load artist details: " + e, "error");
    }
  };

  // --- Playlists Management ---
  async function loadUserPlaylists() {
    try {
      const res = await fetch("/api/playlists");
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load playlists."), "error");
        return;
      }
      userPlaylists = await res.json();
      renderPlaylistsSidebar();
    } catch (e) {
      console.error("Load playlists error:", e);
      showToast("Could not load playlists: " + e, "error");
    }
  }

  function renderPlaylistsSidebar() {
    const sidebar = document.getElementById("user-playlists-container");
    const mobile = document.getElementById("mobile-user-playlists-container");
    if (!sidebar && !mobile) return;

    if (!userPlaylists.length) {
      if (sidebar) sidebar.innerHTML = '<div class="px-3 py-1.5 text-[11px] text-zinc-500 hidden lg:block">No custom playlists</div>';
      if (mobile) mobile.innerHTML = '<div class="text-[11px] text-zinc-500">No custom playlists yet. Use “New playlist” to create one.</div>';
      return;
    }

    const sidebarMarkup = userPlaylists.map((pl) => `
      <div onclick="openPlaylistDetail('${pl.id}')" class="w-full flex items-center justify-center lg:justify-start px-2 lg:px-3 py-2.5 lg:py-1.5 rounded-lg text-zinc-300 hover:text-white hover:bg-zinc-900 transition text-left cursor-pointer group" title="${escapeHtml(pl.name)}">
        <div class="flex items-center space-x-0 lg:space-x-2 truncate">
          <i class="fa-solid fa-music text-purple-400 text-[10px]"></i>
          <span class="hidden lg:inline truncate">${escapeHtml(pl.name)}</span>
        </div>
        <button onclick="event.stopPropagation(); deletePlaylist('${pl.id}')" class="hidden lg:block opacity-0 group-hover:opacity-100 text-zinc-500 hover:text-rose-400 text-xs p-1" title="Delete">
          <i class="fa-solid fa-trash"></i>
        </button>
      </div>
    `).join("");
    if (sidebar) sidebar.innerHTML = sidebarMarkup;

    if (mobile) {
      mobile.innerHTML = userPlaylists.map((pl) => `
        <div class="glass-card p-3 rounded-2xl flex items-center space-x-3 cursor-pointer" onclick="openPlaylistDetail('${pl.id}')">
          <span class="w-10 h-10 rounded-xl bg-purple-500/15 flex items-center justify-center text-purple-400 shrink-0"><i class="fa-solid fa-music"></i></span>
          <span class="min-w-0 flex-1 truncate text-xs font-bold text-white">${escapeHtml(pl.name)}</span>
          <button onclick="event.stopPropagation(); deletePlaylist('${pl.id}')" class="w-11 h-11 flex items-center justify-center text-zinc-500 hover:text-rose-400" title="Delete" aria-label="Delete playlist"><i class="fa-solid fa-trash"></i></button>
        </div>
      `).join("");
    }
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
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Failed to create playlist."), "error");
        return;
      }
      input.value = "";
      closeNewPlaylistModal();
      await loadUserPlaylists();
    } catch (e) {
      console.error("Create playlist error:", e);
      showToast("Failed to create playlist: " + e, "error");
    }
  };

  window.deletePlaylist = async function(id) {
    if (!confirm("Delete this playlist?")) return;
    try {
      const res = await fetch(`/api/playlists/${id}`, { method: "DELETE" });
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Failed to delete playlist."), "error");
        return;
      }
      await loadUserPlaylists();
    } catch (e) {
      console.error("Delete playlist error:", e);
      showToast("Failed to delete playlist: " + e, "error");
    }
  };

  window.loadSmartPlaylist = async function(smartId) {
    try {
      const res = await fetch(`/api/playlists/smart/${encodeURIComponent(smartId)}`);
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load this playlist."), "error");
        return;
      }
      const pl = await res.json();
      displayPlaylistTracks(pl);
    } catch (e) {
      console.error("Load smart playlist error:", e);
      showToast("Could not load this playlist: " + e, "error");
    }
  };

  window.loadStarredPlaylist = async function() {
    try {
      const res = await fetch("/api/starred");
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load liked songs."), "error");
        return;
      }
      const data = await res.json();
      const songs = data.songs || [];
      displayPlaylistTracks({
        name: "Liked Songs",
        comment: "Your personal starred audio collection",
        track_list: songs,
      });
    } catch (e) {
      console.error("Load starred playlist error:", e);
      showToast("Could not load liked songs: " + e, "error");
    }
  };

  window.openPlaylistDetail = async function(plId) {
    try {
      const res = await fetch(`/api/playlists/${encodeURIComponent(plId)}`);
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load this playlist."), "error");
        return;
      }
      const pl = await res.json();
      displayPlaylistTracks(pl);
    } catch (e) {
      console.error("Open playlist detail error:", e);
      showToast("Could not load this playlist: " + e, "error");
    }
  };

  function displayPlaylistTracks(pl) {
    const tracks = uniqueTracks(pl.track_list || pl.tracks || []);
    document.getElementById("detail-cover").src = "/rest/getCoverArt?id=default";
    document.getElementById("detail-type-tag").textContent = "PLAYLIST";
    document.getElementById("detail-title").textContent = pl.name;
    document.getElementById("detail-meta").textContent = `${tracks.length} tracks • ${pl.comment || "Cloud Playlist"}`;

    const tbody = document.getElementById("detail-tracks-body");
    tbody.innerHTML = tracks.map((t, idx) => `
      <tr onclick="setTrackFromList(currentDetailTracks, ${idx})" class="hover:bg-zinc-800/30 transition cursor-pointer">
        <td class="py-3 px-4 text-center font-mono text-zinc-500">${idx + 1}</td>
        <td class="py-3 px-4 font-semibold text-white truncate">${escapeHtml(t.title)}</td>
        <td class="py-3 px-4 text-zinc-300 truncate">${escapeHtml(t.artist_name || "Unknown")}</td>
        <td class="py-3 px-4 text-center"><span class="px-1.5 py-0.5 rounded text-[9px] font-mono uppercase bg-zinc-800 text-zinc-400">${escapeHtml(t.suffix || "mp3")}</span></td>
        <td class="py-3 px-4 text-right font-mono">${fmtTime(t.duration)}</td>
        <td class="py-3 px-4 text-center"><i class="fa-solid fa-play text-zinc-400 hover:text-purple-400 text-xs"></i></td>
      </tr>
    `).join("");

    window.currentDetailTracks = tracks;
    renderMobileTrackList("detail-tracks-mobile", tracks, "currentDetailTracks");
    document.getElementById("detail-play-all-btn").onclick = () => window.playTrackList(tracks, 0);
    wireDetailStarButton(null, null);

    switchStageView("detail");
  }

  // --- Browser Views: Albums & Artists & Library ---
  async function loadAllAlbums() {
    const cont = document.getElementById("all-albums-grid");
    if (!cont) return;
    cont.innerHTML = '<div class="col-span-full py-12 text-center text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading albums...</div>';
    try {
      const res = await fetch("/api/albums");
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load albums."), "error");
        cont.innerHTML = '<div class="col-span-full py-12 text-center text-rose-400">Failed to load albums.</div>';
        return;
      }
      const albums = await res.json();
      cont.innerHTML = albums.map((alb) => `
        <div onclick="openAlbumDetail('${alb.id}')" class="glass-card p-2 sm:p-3 rounded-2xl cursor-pointer group space-y-2">
          <div class="relative rounded-xl overflow-hidden aspect-square bg-zinc-800">
            <img src="/rest/getCoverArt?id=${encodeURIComponent(alb.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
            <button onclick="event.stopPropagation(); playAlbumDirect('${alb.id}')" class="play-overlay-btn absolute bottom-2 right-2 w-11 h-11 rounded-full bg-purple-500 text-white flex items-center justify-center shadow-lg shadow-purple-500/30 hover:scale-110" aria-label="Play album">
              <i class="fa-solid fa-play ml-0.5 text-xs"></i>
            </button>
          </div>
          <div class="space-y-0.5 truncate">
            <div class="text-xs font-bold text-white truncate">${escapeHtml(alb.title)}</div>
            <div class="text-[11px] text-zinc-400 truncate">${escapeHtml(alb.artist_name || "")}</div>
          </div>
        </div>
      `).join("");
    } catch (e) {
      console.error("Load albums error:", e);
      cont.innerHTML = '<div class="col-span-full py-12 text-center text-rose-400">Failed to load albums.</div>';
      showToast("Could not load albums: " + e, "error");
    }
  }

  async function loadAllArtists() {
    const cont = document.getElementById("all-artists-grid");
    if (!cont) return;
    cont.innerHTML = '<div class="col-span-full py-12 text-center text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading artists...</div>';
    try {
      const res = await fetch("/api/artists");
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load artists."), "error");
        cont.innerHTML = '<div class="col-span-full py-12 text-center text-rose-400">Failed to load artists.</div>';
        return;
      }
      const artists = await res.json();
      cont.innerHTML = artists.map((art) => `
        <div onclick="openArtistDetail('${art.id}')" class="glass-card p-2 sm:p-3 rounded-2xl cursor-pointer group text-center space-y-2">
          <div class="w-16 h-16 sm:w-24 sm:h-24 mx-auto rounded-full overflow-hidden bg-zinc-800 border-2 border-zinc-700/60 shadow-lg">
            <img src="/rest/getCoverArt?id=${encodeURIComponent(art.id)}" class="w-full h-full object-cover group-hover:scale-105 transition duration-300" onerror="this.onerror=null;this.src='/rest/getCoverArt?id=default'">
          </div>
          <div class="space-y-0.5 truncate">
            <div class="text-xs font-bold text-white truncate">${escapeHtml(art.name)}</div>
            <div class="text-[10px] text-zinc-400">${art.album_count || 1} albums</div>
          </div>
        </div>
      `).join("");
    } catch (e) {
      console.error("Load artists error:", e);
      cont.innerHTML = '<div class="col-span-full py-12 text-center text-rose-400">Failed to load artists.</div>';
      showToast("Could not load artists: " + e, "error");
    }
  }

  async function loadAllTracks(query = "") {
    const tbody = document.getElementById("library-table-body");
    if (!tbody) return;
    if (libraryAbortController) {
      libraryAbortController.abort();
    }
    const controller = new AbortController();
    libraryAbortController = controller;
    const seq = ++libraryFetchSeq;
    tbody.innerHTML = '<tr><td colspan="7" class="text-center py-12 text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading library...</td></tr>';
    const mobileList = document.getElementById("library-mobile-list");
    if (mobileList) mobileList.innerHTML = '<div class="py-10 text-center text-xs text-zinc-500"><i class="fa-solid fa-spinner fa-spin mr-2"></i>Loading library...</div>';
    try {
      const url = query ? `/api/tracks?q=${encodeURIComponent(query)}&limit=500` : "/api/tracks?limit=500";
      const res = await fetch(url, { signal: controller.signal });
      if (seq !== libraryFetchSeq) return;
      if (!res.ok) {
        showToast(await responseErrorMessage(res, "Could not load the library."), "error");
        tbody.innerHTML = '<tr><td colspan="7" class="text-center py-12 text-rose-400">Failed to load tracks.</td></tr>';
        if (mobileList) mobileList.innerHTML = '<div class="py-10 text-center text-xs text-rose-400">Failed to load tracks.</div>';
        return;
      }
      const loaded = uniqueTracks(await res.json());
      if (seq !== libraryFetchSeq) return;
      fullLibrary = loaded;
      window.fullLibrary = fullLibrary;
      window.filterLibraryFormat(activeLibraryFormat);
    } catch (e) {
      if (e && e.name === "AbortError") return;
      if (seq !== libraryFetchSeq) return;
      console.error("Load library error:", e);
      tbody.innerHTML = '<tr><td colspan="7" class="text-center py-12 text-rose-400">Failed to load tracks.</td></tr>';
      if (mobileList) mobileList.innerHTML = '<div class="py-10 text-center text-xs text-rose-400">Failed to load tracks.</div>';
      showToast("Could not load the library: " + e, "error");
    }
  }

  function renderLibraryTable(tracks) {
    window.renderedLibraryTracks = tracks || [];
    window.fullLibrary = window.fullLibrary && window.fullLibrary.length ? window.fullLibrary : window.renderedLibraryTracks;
    const tbody = document.getElementById("library-table-body");
    if (!tbody) return;
    renderMobileTrackList("library-mobile-list", tracks, "renderedLibraryTracks");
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
    activeLibraryFormat = fmt === "flac" ? "flac" : "all";
    const btnAll = document.getElementById("btn-flt-all");
    const btnFlac = document.getElementById("btn-flt-flac");
    const source = window.fullLibrary || fullLibrary;
    const active = ["bg-zinc-800", "text-white"];
    const idle = ["bg-zinc-900", "text-zinc-400", "hover:text-white"];
    if (btnAll && btnFlac) {
      const selectFlac = fmt === "flac";
      [btnAll, btnFlac].forEach((btn) => {
        btn.classList.remove(...active, ...idle);
        btn.classList.add(...(btn === (selectFlac ? btnFlac : btnAll) ? active : idle));
      });
    }
    if (fmt === "flac") {
      renderLibraryTable(source.filter((t) => (t.suffix || "").toLowerCase() === "flac"));
    } else {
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
          // Keep the mobile search overlay open while results update.
          switchStageView("library", true);
          loadAllTracks(val);
        } else {
          switchStageView("home", true);
        }
      }, 300);
    });
  }

  // --- Shared playback actions (desktop dock + mobile mini player + Now Playing) ---
  function togglePlayback() {
    if (!audio.src && queue.length > 0) {
      window.setTrack(0, true);
      return;
    }
    if (!audio.src) {
      showToast("Select a track to start playback.");
      return;
    }
    if (audio.paused) {
      audio.play().catch((e) => console.warn("Play error:", e));
    } else {
      audio.pause();
    }
  }

  function nextTrack() {
    if (queue.length <= 0) return;
    let nextIdx;
    if (isShuffle && queue.length > 1) {
      nextIdx = Math.floor(Math.random() * (queue.length - 1));
      if (nextIdx >= currentIndex) nextIdx += 1;
    } else if (isShuffle) {
      nextIdx = 0;
    } else {
      nextIdx = (currentIndex + 1) % queue.length;
    }
    window.setTrack(nextIdx, true);
  }

  function prevTrack() {
    if (audio.currentTime > 3) {
      audio.currentTime = 0;
      updateProgressUI();
      return;
    }
    if (queue.length > 0) {
      const prevIdx = (currentIndex - 1 + queue.length) % queue.length;
      window.setTrack(prevIdx, true);
    }
  }

  function toggleShuffle() {
    isShuffle = !isShuffle;
    syncShuffleRepeatUI();
  }

  function toggleRepeat() {
    isRepeat = !isRepeat;
    syncShuffleRepeatUI();
  }

  function applyVolume(value, options = {}) {
    const v = Math.max(0, Math.min(1, value));
    userVolume = v;
    if (volSlider) volSlider.value = String(v);
    updateEffectiveVolume(currentIndex >= 0 ? queue[currentIndex] : null);
    updateVolumeIcon(v);
    savePlayerState();
    if (options.sync !== false && typeof window.setProfilePreference === "function") {
      window.setProfilePreference("volume", v);
    }
  }
  window.applyVolume = applyVolume;

  let previousVolume = 1.0;
  function toggleMute() {
    if (audio.volume > 0) {
      previousVolume = parseFloat((volSlider && volSlider.value) || userVolume) || 1.0;
      applyVolume(0);
    } else {
      applyVolume(previousVolume || 1.0);
    }
  }

  function seekToSeconds(sec) {
    if (!audio.duration || isNaN(audio.duration)) return;
    audio.currentTime = Math.max(0, Math.min(audio.duration, sec));
    updateProgressUI();
    drawWaveform();
  }

  // Bind once via data-action so responsive duplicates share a single handler.
  const actionHandlers = {
    "play-pause": togglePlayback,
    next: nextTrack,
    prev: prevTrack,
    shuffle: toggleShuffle,
    repeat: toggleRepeat,
    mute: toggleMute,
  };
  document.querySelectorAll("[data-action]").forEach((el) => {
    const handler = actionHandlers[el.dataset.action];
    if (handler) el.addEventListener("click", handler);
  });

  if (volSlider) {
    volSlider.addEventListener("input", (e) => applyVolume(parseFloat(e.target.value)));
  }
  [mobileUI.npSeek, desktopUI.seek].forEach((slider) => {
    if (!slider) return;
    let committedOnPointerUp = false;
    slider.addEventListener("pointerdown", () => {
      isSeeking = true;
      committedOnPointerUp = false;
    });
    slider.addEventListener("input", (e) => {
      isSeeking = true;
      updateProgressUI(parseFloat(e.target.value));
    });
    const commitSeek = (value) => {
      isSeeking = false;
      seekToSeconds(parseFloat(value));
    };
    slider.addEventListener("pointerup", (e) => {
      committedOnPointerUp = true;
      commitSeek(e.target.value);
    });
    slider.addEventListener("pointercancel", () => {
      isSeeking = false;
      committedOnPointerUp = false;
      updateProgressUI();
    });
    slider.addEventListener("change", (e) => {
      if (committedOnPointerUp) {
        committedOnPointerUp = false;
        return;
      }
      commitSeek(e.target.value);
    });
  });
  window.addEventListener("pointerup", () => { isSeeking = false; });
  window.addEventListener("pointercancel", () => { isSeeking = false; });

  // Media Session controls (hardware / OS UI) use the same shared actions.
  if ("mediaSession" in navigator) {
    const mediaActions = {
      play: togglePlayback,
      pause: togglePlayback,
      previoustrack: prevTrack,
      nexttrack: nextTrack,
    };
    Object.keys(mediaActions).forEach((action) => {
      try { navigator.mediaSession.setActionHandler(action, mediaActions[action]); } catch (_) {}
    });
  }

  // --- Audio Event Handlers ---
  audio.addEventListener("play", () => {
    updatePlayIcons(true);
    document.body.classList.add("is-playing");
  });

  audio.addEventListener("pause", () => {
    updatePlayIcons(false);
    document.body.classList.remove("is-playing");
    savePlayerState();
  });

  let lastPosSaveTime = 0;
  audio.addEventListener("timeupdate", () => {
    updateProgressUI();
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
    updateProgressUI();
  });

  audio.addEventListener("seeked", () => updateProgressUI());

  audio.addEventListener("ended", () => {
    savePlayerState();
    if (isRepeat) {
      audio.currentTime = 0;
      audio.play().catch(() => {});
    } else if (autoplayNext) {
      nextTrack();
    } else {
      updatePlayIcons(false);
      document.body.classList.remove("is-playing");
    }
  });

  audio.addEventListener("error", (e) => {
    console.error("Audio playback error event:", e, audio.error);
    const src = audio.currentSrc || audio.src;
    const reasonPromise = src === currentStreamSrc ? streamProbe : Promise.resolve(null);
    Promise.resolve(reasonPromise).then((reason) => {
      if ((audio.currentSrc || audio.src) !== src) return;
      showToast(reason || "Playback failed for this track. Verify connection or format.", "error");
      updatePlayIcons(false);
      document.body.classList.remove("is-playing");
    });
  });

  // --- Keyboard Shortcuts ---
  document.addEventListener("keydown", (e) => {
    const tag = (e.target && e.target.tagName) ? e.target.tagName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea") {
      if (e.code === "Escape") e.target.blur();
      return;
    }

    if (e.code === "Escape") {
      closeNowPlaying();
      closeDesktopNowPlaying();
      closeTrackMenu();
      closeMobileMoreMenu();
      if (typeof window.closeThemeSheet === "function") window.closeThemeSheet();
      if (drawerQueue && !drawerQueue.classList.contains("hidden")) toggleQueueDrawer();
      if (drawerViz && !drawerViz.classList.contains("hidden")) toggleVisualizerDrawer();
      return;
    }
    if (e.code === "Space") {
      e.preventDefault();
      togglePlayback();
    } else if (e.code === "ArrowRight") {
      e.preventDefault();
      seekToSeconds(audio.currentTime + 5);
    } else if (e.code === "ArrowLeft") {
      e.preventDefault();
      seekToSeconds(audio.currentTime - 5);
    }
  });

  function updatePlayerThemeUI() {
    if (typeof window.updateThemeSelection === "function") window.updateThemeSelection();
  }

  // --- Initial Boot ---
  loadHomeFeed();
  loadUserPlaylists();
  loadStarredList();
  await restorePlayerState();
  syncShuffleRepeatUI();
  updateProgressUI();
  const initialVolume = parseFloat(volSlider ? volSlider.value : 1);
  updateVolumeIcon(initialVolume);
  window.toggleNowPlayingLyrics(npShowingLyrics, { sync: false });
  updatePlayerThemeUI();

  // Leaving the mobile breakpoint must not leave mobile-only overlays open.
  const desktopQuery = window.matchMedia ? window.matchMedia("(min-width: 768px)") : null;
  if (desktopQuery) {
    const onBreakpointChange = (e) => {
      if (e.matches) {
        closeNowPlaying();
        closeTrackMenu();
        closeMobileMoreMenu();
        closeMobileSearch(false);
      } else {
        closeDesktopNowPlaying();
      }
    };
    if (desktopQuery.addEventListener) desktopQuery.addEventListener("change", onBreakpointChange);
    else if (desktopQuery.addListener) desktopQuery.addListener(onBreakpointChange);
  }
});

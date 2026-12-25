/**
 * MediaMint — Frontend Controller
 * Connects to the FastAPI backend (Render primary + optional configurable fallback APIs) for:
 *   1. URL validation & clipboard paste -> POST /api/info (with loading skeleton)
 *   2. Video/Audio tab & quality selection -> POST /api/download
 *   3. Polling GET /api/progress/{job_id} -> browser-native GET /api/file/{job_id} download
 *   4. Single-pass failover, retry suggestions, and copy-link guidance if cloud IPs are blocked
 */

// Optional local/tunnel backend URL (e.g. Cloudflare Tunnel or ngrok).
// When set, requests go here instead of the default Render backend.
const LOCAL_TUNNEL_URL = "";
const API_BASE_URL = LOCAL_TUNNEL_URL.trim().replace(/\/+$/, "") || "https://mediamint-1jvw.onrender.com";

// Optional fallback downloader API layer.
// Set ENABLE_FALLBACK_APIS to false to use only API_BASE_URL.
// Add compatible MediaMint-style backend URLs (exposing POST /api/info and POST /api/download)
// below if you host backup instances or run a local fallback server. Each URL is tried at most
// once when the primary endpoint fails with BOT_CHECK, HTTP 403, 429, 5xx, timeout, or network error.
const ENABLE_FALLBACK_APIS = true;
const FALLBACK_API_URLS = [
  // "http://127.0.0.1:8000",
  // "https://your-backup-mediamint.example.com",
];

const CLOUD_BLOCK_TITLE = "Free cloud IPs are blocked by YouTube";
const CLOUD_BLOCK_MESSAGE =
  "Free cloud IPs are currently blocked by YouTube's bot verification. Copy this link to use with a local MediaMint backend or another tool.";

const INFO_TIMEOUT_MS = 25000;
const DOWNLOAD_START_TIMEOUT_MS = 15000;
const PROGRESS_TIMEOUT_MS = 12000;
const POLL_INTERVAL_MS = 500;
const MAX_POLL_ERRORS = 3;

const VIDEO_PRESETS = [
  { id: "video-1080p", quality: "1080p", label: "Full HD", ext: "MP4", height: 1080, badge: "Best" },
  { id: "video-720p", quality: "720p", label: "HD", ext: "MP4", height: 720, badge: "Balanced" },
  { id: "video-480p", quality: "480p", label: "SD", ext: "MP4", height: 480, badge: null },
  { id: "video-360p", quality: "360p", label: "Lite", ext: "MP4", height: 360, badge: "Small" },
];

const AUDIO_PRESETS = [
  { id: "audio-320", quality: "320kbps", label: "Studio Audio", ext: "MP3", bitrate: 320, badge: "Best" },
  { id: "audio-128", quality: "128kbps", label: "Standard Audio", ext: "MP3", bitrate: 128, badge: "Compact" },
];

const YOUTUBE_HOSTS = new Set([
  "youtube.com",
  "www.youtube.com",
  "m.youtube.com",
  "music.youtube.com",
  "youtu.be",
  "www.youtu.be",
]);

const state = {
  media: null,
  activeTab: "video",
  selectedFormatId: "video-1080p",
  isFetching: false,
  isDownloading: false,
  sizeMap: new Map(),
  availabilityMap: new Map(),
  activeApiBaseUrl: API_BASE_URL,
  lastRequestedUrl: "",
  fallbackMap: new Map(),
  lastSuggestedPresetId: null,
  pollTimer: null,
  pollToken: 0,
  consecutivePollErrors: 0,
};

const els = {};

/* ---------- Helpers ---------- */

function cacheElements() {
  els.logoImg = document.getElementById("brand-logo-img");
  els.logoFallback = document.getElementById("brand-logo-fallback");

  els.form = document.getElementById("fetch-form");
  els.urlBar = els.form.querySelector(".url-bar");
  els.urlInput = document.getElementById("media-url");
  els.clearBtn = document.getElementById("clear-url-btn");
  els.pasteBtn = document.getElementById("paste-btn");
  els.fetchBtn = document.getElementById("fetch-btn");
  els.fetchSpinner = document.getElementById("fetch-spinner");
  els.fetchIcon = document.getElementById("fetch-icon");
  els.fetchLabel = document.getElementById("fetch-label");
  els.inlineError = document.getElementById("inline-error");
  els.fetchFallbackNotice = document.getElementById("fetch-fallback-notice");
  els.fetchFallbackTitle = document.getElementById("fetch-fallback-title");
  els.fetchFallbackMessage = document.getElementById("fetch-fallback-message");
  els.fetchFallbackCopyBtn = document.getElementById("fetch-fallback-copy-btn");
  els.fetchFallbackDismissBtn = document.getElementById("fetch-fallback-dismiss-btn");

  els.skeleton = document.getElementById("loading-skeleton");
  els.previewSection = document.getElementById("preview-section");
  els.thumbWrapper = document.getElementById("thumb-wrapper");
  els.thumbBackdrop = document.getElementById("preview-thumb-backdrop");
  els.thumbnail = document.getElementById("preview-thumbnail");
  els.typeBadge = document.getElementById("preview-type-badge");
  els.durationBadge = document.getElementById("preview-duration-badge");
  els.title = document.getElementById("preview-title");
  els.channel = document.getElementById("preview-channel");
  els.duration = document.getElementById("preview-duration");
  els.resetPreviewBtn = document.getElementById("reset-preview-btn");

  els.tabTrack = document.querySelector(".tab-track");
  els.tabVideo = document.getElementById("tab-video");
  els.tabAudio = document.getElementById("tab-audio");
  els.panelVideo = document.getElementById("panel-video");
  els.panelAudio = document.getElementById("panel-audio");
  els.videoOptions = document.getElementById("video-options");
  els.audioOptions = document.getElementById("audio-options");

  els.downloadBtn = document.getElementById("download-btn");
  els.downloadIcon = document.getElementById("download-icon");
  els.downloadSpinner = document.getElementById("download-spinner");
  els.downloadLabel = document.getElementById("download-label");

  els.progressContainer = document.getElementById("progress-container");
  els.progressStatus = document.getElementById("progress-status");
  els.progressErrorCode = document.getElementById("progress-error-code");
  els.progressPercent = document.getElementById("progress-percent");
  els.progressRole = document.getElementById("progress-bar-role");
  els.progressFill = document.getElementById("progress-fill");
  els.progressDetail = document.getElementById("progress-detail");
  els.progressFormatTag = document.getElementById("progress-format-tag");
  els.readyActions = document.getElementById("download-ready-actions");
  els.directDownloadLink = document.getElementById("direct-download-link");
  els.retryActions = document.getElementById("retry-actions");
  els.retrySuggestionBtn = document.getElementById("retry-suggestion-btn");
  els.retrySuggestionLabel = document.getElementById("retry-suggestion-label");
  els.retrySameBtn = document.getElementById("retry-same-btn");
  els.copyLinkBtn = document.getElementById("copy-link-btn");

  els.toastContainer = document.getElementById("toast-container");
}

function parseYouTubeUrl(raw) {
  const trimmed = raw.trim();
  if (!trimmed) {
    return { valid: false, error: "Please paste a YouTube Video or Shorts URL." };
  }

  const candidate = /^https?:\/\//i.test(trimmed) ? trimmed : `https://${trimmed}`;
  let parsed;
  try {
    parsed = new URL(candidate);
  } catch {
    return { valid: false, error: "That doesn't look like a valid URL." };
  }

  if (!["http:", "https:"].includes(parsed.protocol)) {
    return { valid: false, error: "Only http and https YouTube URLs are supported." };
  }

  if (!YOUTUBE_HOSTS.has(parsed.hostname.toLowerCase())) {
    return { valid: false, error: "Only YouTube watch, Shorts, and youtu.be links are supported." };
  }

  const path = parsed.pathname.toLowerCase();
  const isShort = path.startsWith("/shorts/");
  const isYoutuBe = parsed.hostname.toLowerCase().includes("youtu.be") && path.length > 1;
  const hasWatchId = path.replace(/\/+$/, "") === "/watch" && Boolean(parsed.searchParams.get("v"));
  const isEmbedOrLive = path.startsWith("/embed/") || path.startsWith("/live/");

  if (!isShort && !isYoutuBe && !hasWatchId && !isEmbedOrLive) {
    return { valid: false, error: "Please include a specific YouTube video or Shorts link." };
  }

  return { valid: true, url: parsed.toString(), isShort };
}

function formatDuration(value) {
  if (typeof value === "string" && /^\d{1,2}(:\d{2}){1,2}$/.test(value.trim())) {
    return value.trim();
  }
  const totalSeconds = Number(value);
  if (!Number.isFinite(totalSeconds) || totalSeconds < 0) {
    return "0:00";
  }
  const hours = Math.floor(totalSeconds / 3600);
  const minutes = Math.floor((totalSeconds % 3600) / 60);
  const seconds = Math.floor(totalSeconds % 60);
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(seconds).padStart(2, "0")}`;
  }
  return `${minutes}:${String(seconds).padStart(2, "0")}`;
}

function formatEta(seconds) {
  const num = Number(seconds);
  if (!Number.isFinite(num) || num <= 0) return null;
  const total = Math.ceil(num);
  if (total < 60) return `${total}s`;
  const mins = Math.floor(total / 60);
  const secs = total % 60;
  return `${mins}m ${String(secs).padStart(2, "0")}s`;
}

function formatBytes(bytes) {
  const num = Number(bytes);
  if (!Number.isFinite(num) || num <= 0) {
    return null;
  }
  const units = ["B", "KB", "MB", "GB"];
  let size = num;
  let unitIdx = 0;
  while (size >= 1024 && unitIdx < units.length - 1) {
    size /= 1024;
    unitIdx += 1;
  }
  const decimals = unitIdx <= 1 ? 0 : 1;
  return `${size.toFixed(decimals)} ${units[unitIdx]}`;
}

function getAllPresets() {
  return [...VIDEO_PRESETS, ...AUDIO_PRESETS];
}

function getSelectedPreset() {
  return getAllPresets().find((item) => item.id === state.selectedFormatId) || VIDEO_PRESETS[0];
}

function isPresetAvailable(presetId) {
  return state.availabilityMap.get(presetId) !== false;
}

function setInlineError(message) {
  if (message) {
    els.inlineError.textContent = message;
    els.inlineError.classList.remove("hidden");
    els.urlBar.classList.add("is-invalid");
  } else {
    els.inlineError.textContent = "";
    els.inlineError.classList.add("hidden");
    els.urlBar.classList.remove("is-invalid");
  }
}

/* ---------- Logo Fallback Check ---------- */

function ensureLogoFallback() {
  if (!els.logoImg || !els.logoFallback) return;
  if (els.logoImg.complete && els.logoImg.naturalWidth > 0) {
    els.logoImg.classList.remove("hidden");
    els.logoFallback.classList.add("hidden");
  } else {
    els.logoImg.classList.add("hidden");
    els.logoFallback.classList.remove("hidden");
  }
}

/* ---------- Toast Notifications ---------- */

const TOAST_STYLES = {
  success: {
    border: "border-emerald-400/35",
    iconColor: "text-emerald-400",
    barColor: "bg-gradient-to-r from-emerald-400 to-cyan-400",
    role: "status",
    icon: `<svg class="h-5 w-5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m8.5 12.5 2.4 2.4 4.8-5"/></svg>`,
  },
  error: {
    border: "border-rose-500/40",
    iconColor: "text-rose-400",
    barColor: "bg-rose-500",
    role: "alert",
    icon: `<svg class="h-5 w-5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="m15 9-6 6m0-6 6 6"/></svg>`,
  },
  warning: {
    border: "border-amber-400/40",
    iconColor: "text-amber-300",
    barColor: "bg-amber-400",
    role: "status",
    icon: `<svg class="h-5 w-5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3 9 16H3z"/><path d="M12 10v4m0 3h.01"/></svg>`,
  },
  info: {
    border: "border-cyan-400/35",
    iconColor: "text-cyan-400",
    barColor: "bg-gradient-to-r from-cyan-400 to-emerald-400",
    role: "status",
    icon: `<svg class="h-5 w-5 shrink-0" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 16v-4m0-4h.01"/></svg>`,
  },
};

function showToast(message, type = "info", durationMs = 4500) {
  const cfg = TOAST_STYLES[type] || TOAST_STYLES.info;
  const toast = document.createElement("div");
  toast.className = `toast rounded-2xl border ${cfg.border} px-4 py-3.5 text-sm text-slate-100`;
  toast.setAttribute("role", cfg.role);
  toast.setAttribute("aria-live", type === "error" ? "assertive" : "polite");

  const inner = document.createElement("div");
  inner.className = "flex items-start gap-3";

  const iconWrap = document.createElement("span");
  iconWrap.className = `mt-0.5 ${cfg.iconColor}`;
  iconWrap.setAttribute("aria-hidden", "true");
  iconWrap.innerHTML = cfg.icon;

  const text = document.createElement("p");
  text.className = "flex-1 leading-snug text-slate-200 break-words";
  text.textContent = message;

  const closeBtn = document.createElement("button");
  closeBtn.type = "button";
  closeBtn.className =
    "shrink-0 rounded-lg p-1 text-slate-400 transition hover:bg-white/10 hover:text-white focus:outline-none focus-visible:ring-2 focus-visible:ring-cyan-400/70";
  closeBtn.setAttribute("aria-label", "Dismiss notification");
  closeBtn.innerHTML = `<svg class="h-4 w-4" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M18 6 6 18M6 6l12 12"/></svg>`;

  const timerBar = document.createElement("span");
  timerBar.className = `toast-timer ${cfg.barColor}`;
  timerBar.style.animationDuration = `${durationMs}ms`;

  inner.append(iconWrap, text, closeBtn);
  toast.append(inner, timerBar);
  els.toastContainer.appendChild(toast);

  // Cap visible stack to 4 notifications
  while (els.toastContainer.children.length > 4) {
    els.toastContainer.firstElementChild.remove();
  }

  let dismissed = false;
  let remaining = durationMs;
  let startTime = Date.now();
  let timeoutId = null;

  const dismiss = () => {
    if (dismissed) return;
    dismissed = true;
    window.clearTimeout(timeoutId);
    toast.classList.add("is-leaving");
    toast.addEventListener("animationend", () => toast.remove(), { once: true });
    window.setTimeout(() => toast.remove(), 350);
  };

  const schedule = (ms) => {
    startTime = Date.now();
    timeoutId = window.setTimeout(dismiss, ms);
  };

  schedule(remaining);
  closeBtn.addEventListener("click", dismiss);
  toast.addEventListener("mouseenter", () => {
    window.clearTimeout(timeoutId);
    remaining = Math.max(400, remaining - (Date.now() - startTime));
  });
  toast.addEventListener("mouseleave", () => {
    if (!dismissed) schedule(remaining);
  });
}

/* ---------- HTTP Helper with Timeout & Error Normalization ---------- */

async function fetchWithTimeout(url, options = {}, timeoutMs = 15000) {
  const controller = new AbortController();
  const timeoutId = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    return await fetch(url, { ...options, signal: controller.signal });
  } finally {
    window.clearTimeout(timeoutId);
  }
}

async function extractErrorPayload(response, fallbackMessage) {
  try {
    const data = await response.json();
    const errorCode =
      typeof data?.error_code === "string" && data.error_code.trim()
        ? data.error_code.trim()
        : null;
    const suggestedQuality =
      typeof data?.suggested_quality === "string" && data.suggested_quality.trim()
        ? data.suggested_quality.trim()
        : null;
    let detail = fallbackMessage;
    if (typeof data?.detail === "string" && data.detail.trim()) {
      detail = data.detail.trim();
    } else if (typeof data?.message === "string" && data.message.trim()) {
      detail = data.message.trim();
    } else if (Array.isArray(data?.detail) && data.detail[0]?.msg) {
      detail = String(data.detail[0].msg);
    }
    return { detail, errorCode, suggestedQuality };
  } catch {
    return { detail: fallbackMessage, errorCode: null, suggestedQuality: null };
  }
}

function classifyApiError(status, detail, fallbackMessage, errorCode = null) {
  const text = detail || fallbackMessage;
  if (errorCode === "BOT_CHECK") {
    return {
      statusLabel: "Verification required",
      errorCode: "BOT_CHECK",
      message: text || "YouTube requested bot verification. Try again shortly or update yt-dlp.",
      toastType: "warning",
    };
  }
  if (errorCode === "FORMAT_UNAVAILABLE" || status === 422) {
    return {
      statusLabel: "Quality unavailable",
      errorCode: "FORMAT_UNAVAILABLE",
      message: text || "The requested quality isn't available for this video.",
      toastType: "warning",
    };
  }
  if (errorCode === "MERGE_FAILED") {
    return {
      statusLabel: "Processing failed",
      errorCode: "MERGE_FAILED",
      message: text || "Could not merge or convert streams with ffmpeg. Try another quality.",
      toastType: "error",
    };
  }
  if (errorCode === "FFMPEG_MISSING" || status === 503 || /ffmpeg/i.test(text)) {
    return {
      statusLabel: "FFmpeg missing",
      errorCode: "FFMPEG_MISSING",
      message:
        "FFmpeg is required on the server to merge MP4 streams or extract MP3 audio. Install ffmpeg, add it to PATH, and restart the backend.",
      toastType: "error",
    };
  }
  if (errorCode === "VIDEO_UNAVAILABLE") {
    return {
      statusLabel: "Video unavailable",
      errorCode: "VIDEO_UNAVAILABLE",
      message: text || "This video is private, removed, or region-restricted.",
      toastType: "error",
    };
  }
  if (errorCode === "NETWORK_TIMEOUT" || status === 504) {
    return {
      statusLabel: "Timed out",
      errorCode: "NETWORK_TIMEOUT",
      message: text || "Timed out waiting for YouTube. Please retry in a moment.",
      toastType: "warning",
    };
  }
  if (status === 429 || errorCode === "RATE_LIMITED") {
    return {
      statusLabel: "Please wait",
      errorCode: "RATE_LIMITED",
      message: text || "Too many requests. Wait a moment and retry.",
      toastType: "warning",
    };
  }
  if (status === 400 || errorCode === "INVALID_URL" || errorCode === "INVALID_OPTION") {
    return {
      statusLabel: "Invalid request",
      errorCode: errorCode || "INVALID_URL",
      message: text,
      toastType: "warning",
    };
  }
  if (status === 404 || errorCode === "JOB_NOT_FOUND") {
    return {
      statusLabel: "Job expired",
      errorCode: errorCode || "JOB_NOT_FOUND",
      message: text || "Download job was not found or has expired. Please retry.",
      toastType: "warning",
    };
  }
  return {
    statusLabel: "Download failed",
    errorCode: errorCode || "EXTRACTION_FAILED",
    message: text || "Could not retrieve this media from YouTube.",
    toastType: "error",
  };
}

function classifyNetworkError(error) {
  if (error?.name === "AbortError") {
    return {
      statusLabel: "Request timed out",
      message: "The server took too long to respond. Please check your connection and try again.",
    };
  }
  return {
    statusLabel: "Backend unreachable",
    message: `Cannot reach MediaMint API (${API_BASE_URL}). Make sure uvicorn is running and try again.`,
  };
}

/* ---------- Format Selector Rendering ---------- */

function mapBackendFormats(rawFormats, durationSeconds) {
  state.sizeMap.clear();
  state.availabilityMap.clear();
  state.fallbackMap.clear();

  const formats = Array.isArray(rawFormats) ? rawFormats : [];
  const hasAnyFormats = formats.length > 0;
  const hasVideoEntries = formats.some((fmt) => String(fmt.type || "").toLowerCase() === "video");
  const hasAudioEntries = formats.some((fmt) => String(fmt.type || "").toLowerCase() === "audio");

  for (const preset of VIDEO_PRESETS) {
    const match = formats.find((fmt) => {
      const h = Number(fmt.height);
      const q = String(fmt.quality || fmt.resolution || fmt.format_note || "").toLowerCase();
      return (
        String(fmt.type || "").toLowerCase() !== "audio" &&
        (h === preset.height || q === preset.quality)
      );
    });

    if (match) {
      state.availabilityMap.set(preset.id, match.available !== false);
      const bytes = match.filesize || match.filesize_approx || match.estimated_size_bytes;
      const formatted = formatBytes(bytes) || match.estimated_size || match.size_label || null;
      if (formatted) state.sizeMap.set(preset.id, formatted);
      if (match.fallback_quality) state.fallbackMap.set(preset.id, String(match.fallback_quality));
    } else if (hasAnyFormats || hasVideoEntries) {
      state.availabilityMap.set(preset.id, false);
    } else {
      state.availabilityMap.set(preset.id, true);
    }
  }

  for (const preset of AUDIO_PRESETS) {
    const match = formats.find((fmt) => {
      const abr = Number(fmt.abr || fmt.bitrate);
      const q = String(fmt.quality || fmt.format_note || "").toLowerCase();
      const isAudio =
        String(fmt.type || "").toLowerCase() === "audio" ||
        String(fmt.ext || "").toLowerCase() === "mp3" ||
        q.includes(`${preset.bitrate}`);
      return isAudio && (Math.abs(abr - preset.bitrate) <= 24 || q.includes(`${preset.bitrate}`));
    });

    if (match) {
      state.availabilityMap.set(preset.id, match.available !== false);
      const bytes = match.filesize || match.filesize_approx || match.estimated_size_bytes;
      const formatted = formatBytes(bytes) || match.estimated_size || match.size_label || null;
      if (formatted) state.sizeMap.set(preset.id, formatted);
      if (match.fallback_quality) state.fallbackMap.set(preset.id, String(match.fallback_quality));
    } else if (hasAnyFormats && !hasAudioEntries) {
      state.availabilityMap.set(preset.id, false);
    } else {
      state.availabilityMap.set(preset.id, true);
      if (Number.isFinite(durationSeconds) && durationSeconds > 0) {
        const approxBytes = ((preset.bitrate * 1000) / 8) * durationSeconds;
        const formatted = formatBytes(approxBytes);
        if (formatted) state.sizeMap.set(preset.id, `~${formatted}`);
      }
    }
  }

  // Ensure selected format is available in the active tab; if no video tier exists, switch to Audio.
  const videoAvailable = VIDEO_PRESETS.some((p) => isPresetAvailable(p.id));
  const audioAvailable = AUDIO_PRESETS.some((p) => isPresetAvailable(p.id));
  if (state.activeTab === "video" && !videoAvailable && audioAvailable) {
    state.activeTab = "audio";
  }

  const tabPresets = state.activeTab === "video" ? VIDEO_PRESETS : AUDIO_PRESETS;
  if (
    !tabPresets.some((p) => p.id === state.selectedFormatId) ||
    !isPresetAvailable(state.selectedFormatId)
  ) {
    const firstAvailable = tabPresets.find((p) => isPresetAvailable(p.id)) || tabPresets[0];
    state.selectedFormatId = firstAvailable.id;
  }
}

function findPresetByQuality(qualityLabel) {
  if (!qualityLabel) return null;
  const normalized = String(qualityLabel).trim().toLowerCase();
  return (
    getAllPresets().find((p) => p.quality.toLowerCase() === normalized) ||
    null
  );
}

function pickSuggestedPreset(failedPresetId, backendSuggestedQuality) {
  const fromBackend = findPresetByQuality(backendSuggestedQuality);
  if (fromBackend && fromBackend.id !== failedPresetId && isPresetAvailable(fromBackend.id)) {
    return fromBackend;
  }

  const fromMap = findPresetByQuality(state.fallbackMap.get(failedPresetId));
  if (fromMap && fromMap.id !== failedPresetId && isPresetAvailable(fromMap.id)) {
    return fromMap;
  }

  const sameTabAlt = (failedPresetId.startsWith("audio-") ? AUDIO_PRESETS : VIDEO_PRESETS).find(
    (p) => p.id !== failedPresetId && isPresetAvailable(p.id)
  );
  if (sameTabAlt) return sameTabAlt;

  const otherTabAlt = getAllPresets().find(
    (p) => p.id !== failedPresetId && isPresetAvailable(p.id)
  );
  return otherTabAlt || null;
}

function buildFormatCard(preset) {
  const available = isPresetAvailable(preset.id);
  const isSelected = available && state.selectedFormatId === preset.id;
  const estSize = state.sizeMap.get(preset.id);

  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "format-card";
  btn.disabled = !available;
  btn.setAttribute("role", "radio");
  btn.setAttribute("aria-checked", String(isSelected));
  btn.setAttribute("aria-disabled", String(!available));
  btn.dataset.formatId = preset.id;

  const topRow = document.createElement("div");
  topRow.className = "flex w-full items-start justify-between gap-2";

  const titleWrap = document.createElement("div");
  titleWrap.className = "min-w-0";

  const qualityLine = document.createElement("div");
  qualityLine.className = "flex flex-wrap items-center gap-1.5";

  const qualityEl = document.createElement("span");
  qualityEl.className = "text-sm sm:text-base font-bold text-white leading-tight";
  qualityEl.textContent = preset.quality;

  qualityLine.appendChild(qualityEl);

  if (preset.badge && available) {
    const badge = document.createElement("span");
    badge.className =
      preset.badge === "Best"
        ? "rounded-md bg-emerald-500/15 border border-emerald-400/25 px-1.5 py-0.5 text-[9px] font-bold uppercase tracking-wider text-emerald-300"
        : "rounded-md bg-white/[0.06] border border-white/10 px-1.5 py-0.5 text-[9px] font-semibold uppercase tracking-wider text-slate-300";
    badge.textContent = preset.badge;
    qualityLine.appendChild(badge);
  }

  const subLabel = document.createElement("p");
  subLabel.className = "mt-0.5 text-[11px] text-slate-400";
  subLabel.textContent = available ? `${preset.label} · ${preset.ext}` : "Unavailable";

  titleWrap.append(qualityLine, subLabel);

  const dot = document.createElement("span");
  dot.className = "format-dot mt-1 shrink-0";
  dot.setAttribute("aria-hidden", "true");

  topRow.append(titleWrap, dot);

  const bottomRow = document.createElement("div");
  bottomRow.className = "flex w-full items-center justify-between gap-2 pt-2 border-t border-white/[0.06]";

  const sizeLabel = document.createElement("span");
  if (!available) {
    sizeLabel.className = "font-mono text-[11px] text-slate-500";
    sizeLabel.textContent = "—";
  } else if (estSize) {
    sizeLabel.className = "font-mono text-[11px] font-medium text-cyan-300 tabular-nums";
    sizeLabel.textContent = estSize;
  } else {
    sizeLabel.className = "font-mono text-[11px] text-slate-500";
    sizeLabel.textContent = "Size unknown";
  }

  const extPill = document.createElement("span");
  extPill.className = "font-mono text-[10px] font-semibold text-slate-400";
  extPill.textContent = preset.ext;

  bottomRow.append(sizeLabel, extPill);
  btn.append(topRow, bottomRow);

  btn.addEventListener("click", () => {
    if (!available) return;
    selectFormat(preset.id);
  });
  btn.addEventListener("keydown", (event) => handleFormatKeydown(event, preset.id));

  return btn;
}

function renderFormats() {
  els.videoOptions.replaceChildren(...VIDEO_PRESETS.map(buildFormatCard));
  els.audioOptions.replaceChildren(...AUDIO_PRESETS.map(buildFormatCard));
  updateDownloadButtonLabel();
}

function selectFormat(formatId) {
  if (!isPresetAvailable(formatId)) return;
  state.selectedFormatId = formatId;
  const allCards = document.querySelectorAll(".format-card");
  allCards.forEach((card) => {
    card.setAttribute("aria-checked", String(card.dataset.formatId === formatId));
  });
  updateDownloadButtonLabel();
}

function handleFormatKeydown(event, currentId) {
  const list = (state.activeTab === "video" ? VIDEO_PRESETS : AUDIO_PRESETS).filter((p) =>
    isPresetAvailable(p.id)
  );
  const idx = list.findIndex((item) => item.id === currentId);
  if (idx === -1 || list.length <= 1) return;

  let nextIdx = idx;
  if (event.key === "ArrowRight" || event.key === "ArrowDown") {
    nextIdx = (idx + 1) % list.length;
  } else if (event.key === "ArrowLeft" || event.key === "ArrowUp") {
    nextIdx = (idx - 1 + list.length) % list.length;
  } else {
    return;
  }

  event.preventDefault();
  const nextId = list[nextIdx].id;
  selectFormat(nextId);
  const nextBtn = document.querySelector(`.format-card[data-format-id="${nextId}"]`);
  if (nextBtn) nextBtn.focus();
}

function switchTab(tabName) {
  if (tabName !== "video" && tabName !== "audio") return;
  state.activeTab = tabName;
  els.tabTrack.dataset.active = tabName;

  const isVideo = tabName === "video";
  els.tabVideo.setAttribute("aria-selected", String(isVideo));
  els.tabAudio.setAttribute("aria-selected", String(!isVideo));
  els.panelVideo.classList.toggle("hidden", !isVideo);
  els.panelAudio.classList.toggle("hidden", isVideo);

  const presets = isVideo ? VIDEO_PRESETS : AUDIO_PRESETS;
  if (
    !presets.some((p) => p.id === state.selectedFormatId) ||
    !isPresetAvailable(state.selectedFormatId)
  ) {
    const firstAvailable = presets.find((p) => isPresetAvailable(p.id)) || presets[0];
    selectFormat(firstAvailable.id);
  } else {
    updateDownloadButtonLabel();
  }
}

function updateDownloadButtonLabel() {
  if (state.isDownloading) return;
  const preset = getSelectedPreset();
  const available = isPresetAvailable(preset.id);
  els.downloadBtn.disabled = !state.media || !available;
  const kind = preset.ext === "MP3" ? "Audio" : "Video";
  els.downloadLabel.textContent = `Download ${kind} · ${preset.quality} ${preset.ext}`;
}

/* ---------- Preview Rendering ---------- */

function renderPreview(data, fallbackIsShort = false) {
  state.media = data;
  const isShort = Boolean(data.is_short ?? fallbackIsShort);
  const durationStr = data.duration_string || formatDuration(data.duration);
  const durationNum = Number(data.duration);

  els.title.textContent = data.title || "Untitled Video";
  els.title.title = data.title || "";
  els.channel.textContent = data.channel || data.uploader || "Unknown Channel";
  els.duration.textContent = durationStr;
  els.durationBadge.textContent = durationStr;
  els.typeBadge.textContent = isShort ? "Shorts" : "Video";

  if (isShort) {
    els.typeBadge.className =
      "absolute left-2.5 top-2.5 z-20 inline-flex items-center gap-1 rounded-md border border-cyan-400/35 bg-black/70 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider text-cyan-300 backdrop-blur-md";
    els.thumbnail.className = "relative z-10 mx-auto h-full w-auto max-w-full object-contain";
    els.thumbBackdrop.classList.remove("hidden");
  } else {
    els.typeBadge.className =
      "absolute left-2.5 top-2.5 z-20 inline-flex items-center gap-1 rounded-md border border-emerald-400/30 bg-black/70 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wider text-emerald-300 backdrop-blur-md";
    els.thumbnail.className =
      "relative z-10 h-full w-full object-cover transition-transform duration-500 hover:scale-[1.03]";
    els.thumbBackdrop.classList.add("hidden");
  }

  if (data.thumbnail) {
    els.thumbnail.src = data.thumbnail;
    els.thumbBackdrop.src = data.thumbnail;
  } else {
    els.thumbnail.removeAttribute("src");
    els.thumbBackdrop.removeAttribute("src");
  }

  state.activeTab = "video";
  state.selectedFormatId = VIDEO_PRESETS[0].id;
  mapBackendFormats(data.formats, Number.isFinite(durationNum) ? durationNum : null);
  switchTab(state.activeTab);
  renderFormats();
  hideProgress();

  els.previewSection.classList.remove("hidden", "animate-card-in");
  void els.previewSection.offsetWidth;
  els.previewSection.classList.add("animate-card-in");
}

function stopPolling() {
  state.pollToken += 1;
  state.consecutivePollErrors = 0;
  if (state.pollTimer !== null) {
    window.clearTimeout(state.pollTimer);
    state.pollTimer = null;
  }
}

function resetPreview() {
  stopPolling();
  setDownloading(false);
  state.media = null;
  state.lastSuggestedPresetId = null;
  state.sizeMap.clear();
  state.availabilityMap.clear();
  state.fallbackMap.clear();
  state.selectedFormatId = VIDEO_PRESETS[0].id;
  switchTab("video");
  selectFormat(VIDEO_PRESETS[0].id);
  els.previewSection.classList.add("hidden");
  hideProgress();
}

/* ---------- Lightweight Preparation & Retry Controls ---------- */

function setProgress({
  percent = 0,
  status = "",
  detail = "",
  mode = "active",
  formatTag = "",
  badgeText = null,
  errorCode = null,
  downloadUrl = null,
  filename = null,
  showRetry = false,
  suggestedPreset = null,
}) {
  els.progressContainer.classList.remove("hidden");
  els.progressStatus.textContent = status;
  els.progressDetail.textContent = detail;
  els.progressFormatTag.textContent = formatTag;

  if (errorCode) {
    els.progressErrorCode.textContent = errorCode;
    els.progressErrorCode.classList.remove("hidden");
  } else {
    els.progressErrorCode.textContent = "";
    els.progressErrorCode.classList.add("hidden");
  }

  els.progressFill.classList.remove("is-indeterminate", "is-complete", "is-error");

  if (mode === "indeterminate") {
    els.progressFill.classList.add("is-indeterminate");
    els.progressPercent.textContent = badgeText || "Preparing…";
    els.progressRole.removeAttribute("aria-valuenow");
  } else {
    const clamped = Math.max(0, Math.min(100, Math.round(percent)));
    els.progressFill.style.width = `${clamped}%`;
    els.progressPercent.textContent =
      badgeText || (mode === "complete" ? "Started" : mode === "error" ? "Failed" : `${clamped}%`);
    els.progressRole.setAttribute("aria-valuenow", String(clamped));
    if (mode === "complete") els.progressFill.classList.add("is-complete");
    if (mode === "error") els.progressFill.classList.add("is-error");
  }

  if (mode === "complete" && downloadUrl) {
    const absoluteUrl = /^https?:\/\//i.test(downloadUrl)
      ? downloadUrl
      : `${API_BASE_URL}${downloadUrl}`;
    els.directDownloadLink.href = absoluteUrl;
    if (filename) els.directDownloadLink.download = filename;
    els.readyActions.classList.remove("hidden");
  } else {
    els.readyActions.classList.add("hidden");
  }

  if (showRetry) {
    els.retryActions.classList.remove("hidden");
    if (suggestedPreset) {
      state.lastSuggestedPresetId = suggestedPreset.id;
      els.retrySuggestionLabel.textContent = `Retry with ${suggestedPreset.quality} ${suggestedPreset.ext}`;
      els.retrySuggestionBtn.classList.remove("hidden");
    } else {
      state.lastSuggestedPresetId = null;
      els.retrySuggestionBtn.classList.add("hidden");
    }
  } else {
    state.lastSuggestedPresetId = null;
    els.retryActions.classList.add("hidden");
    els.retrySuggestionBtn.classList.add("hidden");
  }
}

function hideProgress() {
  state.lastSuggestedPresetId = null;
  els.progressContainer.classList.add("hidden");
  els.progressErrorCode.classList.add("hidden");
  els.readyActions.classList.add("hidden");
  els.retryActions.classList.add("hidden");
  els.retrySuggestionBtn.classList.add("hidden");
  els.copyLinkBtn.classList.add("hidden");
  els.progressFill.classList.remove("is-indeterminate", "is-complete", "is-error");
  els.progressFill.style.width = "0%";
}

/* ---------- Fallback API Helpers ---------- */

function normalizeBaseUrl(rawUrl) {
  const trimmed = String(rawUrl || "").trim().replace(/\/+$/, "");
  if (!/^https?:\/\//i.test(trimmed)) return null;
  return trimmed;
}

function getCandidateApiUrls(preferredBase = API_BASE_URL) {
  const seen = new Set();
  const ordered = [];
  const primary = normalizeBaseUrl(preferredBase);
  if (primary) {
    seen.add(primary);
    ordered.push(primary);
  }
  if (ENABLE_FALLBACK_APIS && Array.isArray(FALLBACK_API_URLS)) {
    const defaultPrimary = normalizeBaseUrl(API_BASE_URL);
    if (defaultPrimary && !seen.has(defaultPrimary)) {
      seen.add(defaultPrimary);
      ordered.push(defaultPrimary);
    }
    for (const candidate of FALLBACK_API_URLS) {
      const normalized = normalizeBaseUrl(candidate);
      if (normalized && !seen.has(normalized)) {
        seen.add(normalized);
        ordered.push(normalized);
      }
    }
  }
  return ordered;
}

function resolveApiUrl(urlOrPath, baseUrl = state.activeApiBaseUrl || API_BASE_URL) {
  const target = String(urlOrPath || "");
  if (/^https?:\/\//i.test(target)) return target;
  const cleanBase = normalizeBaseUrl(baseUrl) || normalizeBaseUrl(API_BASE_URL) || "";
  return `${cleanBase}${target.startsWith("/") ? "" : "/"}${target}`;
}

function shouldTryFallback(status, errorCode, isNetworkError = false) {
  if (isNetworkError) return true;
  if (errorCode === "BOT_CHECK") return true;
  if (errorCode === "INVALID_URL" || errorCode === "INVALID_OPTION") return false;
  if (errorCode === "FORMAT_UNAVAILABLE" || errorCode === "VIDEO_UNAVAILABLE") return false;
  return [403, 429, 500, 502, 503, 504].includes(status);
}

function isBotOrCloudBlock(status, errorCode, message) {
  if (errorCode === "BOT_CHECK" || status === 403) return true;
  return /not a bot|bot verification|sign in to confirm|captcha|cloud ip/i.test(
    String(message || "")
  );
}

function normalizeInfoPayload(data, canonicalUrl, fallbackIsShort) {
  const thumbnail =
    data?.thumbnail ||
    (Array.isArray(data?.thumbnails) && data.thumbnails[0]?.url) ||
    "";
  return {
    ...data,
    url: data?.url || canonicalUrl,
    title: data?.title || "Untitled Video",
    channel: data?.channel || data?.uploader || data?.author || "Unknown Channel",
    thumbnail,
    is_short: Boolean(data?.is_short ?? fallbackIsShort),
    formats: Array.isArray(data?.formats) ? data.formats : [],
  };
}

function showFetchFallbackNotice(title, message) {
  els.fetchFallbackTitle.textContent = title;
  els.fetchFallbackMessage.textContent = message;
  els.fetchFallbackNotice.classList.remove("hidden");
}

function hideFetchFallbackNotice() {
  els.fetchFallbackNotice.classList.add("hidden");
}

async function copyCurrentLink() {
  const link = (
    state.media?.url ||
    state.lastRequestedUrl ||
    els.urlInput.value ||
    ""
  ).trim();
  if (!link) {
    showToast("Paste a YouTube link first.", "warning", 3000);
    return;
  }

  try {
    if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
      await navigator.clipboard.writeText(link);
    } else {
      const textarea = document.createElement("textarea");
      textarea.value = link;
      textarea.setAttribute("readonly", "");
      textarea.style.position = "fixed";
      textarea.style.opacity = "0";
      document.body.appendChild(textarea);
      textarea.select();
      const copied = document.execCommand("copy");
      textarea.remove();
      if (!copied) throw new Error("Copy failed");
    }
    showToast("Link copied — paste it into a local MediaMint server or another tool.", "success", 3800);
  } catch {
    showToast("Could not copy automatically. Select and copy the URL from the input box.", "warning", 4200);
    els.urlInput.focus();
    els.urlInput.select();
  }
}

/* ---------- Loading States ---------- */

function setFetching(active) {
  state.isFetching = active;
  els.fetchBtn.disabled = active;
  els.pasteBtn.disabled = active;
  els.urlInput.disabled = active;
  els.fetchSpinner.classList.toggle("hidden", !active);
  els.fetchIcon.classList.toggle("hidden", active);
  els.fetchLabel.textContent = active ? "Fetching…" : "Fetch";
  els.skeleton.classList.toggle("hidden", !active);
}

function setDownloading(active) {
  state.isDownloading = active;
  els.downloadBtn.disabled = active || !state.media;
  els.fetchBtn.disabled = active || state.isFetching;
  els.tabVideo.disabled = active;
  els.tabAudio.disabled = active;
  els.downloadSpinner.classList.toggle("hidden", !active);
  els.downloadIcon.classList.toggle("hidden", active);
  if (active) {
    els.downloadLabel.textContent = "Preparing stream…";
  } else {
    updateDownloadButtonLabel();
  }
}

/* ---------- Browser-Native File Download Trigger ---------- */

function triggerFileDownload(fileUrl, filename, baseUrl = state.activeApiBaseUrl) {
  const absoluteUrl = resolveApiUrl(fileUrl, baseUrl);
  const link = document.createElement("a");
  link.href = absoluteUrl;
  if (filename) link.download = filename;
  link.rel = "noopener";
  link.style.display = "none";
  document.body.appendChild(link);
  link.click();
  link.remove();
}

function showDownloadFailure(
  failedPresetId,
  classified,
  formatTag,
  suggestedQuality,
  showCopyLink = false
) {
  const suggestedPreset = pickSuggestedPreset(failedPresetId, suggestedQuality);
  setProgress({
    percent: 100,
    status: classified.statusLabel,
    detail: suggestedPreset
      ? `${classified.message} Closest working option: ${suggestedPreset.quality} ${suggestedPreset.ext}.`
      : classified.message,
    mode: "error",
    formatTag,
    badgeText: "Failed",
    errorCode: classified.errorCode,
    showRetry: true,
    suggestedPreset,
  });
  els.copyLinkBtn.classList.toggle("hidden", !showCopyLink);
  showToast(
    suggestedPreset
      ? `${classified.message} Try ${suggestedPreset.quality} ${suggestedPreset.ext}.`
      : classified.message,
    classified.toastType,
    6500
  );
}

/* ---------- API Actions ---------- */

async function handleFetch(event) {
  event.preventDefault();
  if (state.isFetching || state.isDownloading) return;

  const check = parseYouTubeUrl(els.urlInput.value);
  if (!check.valid) {
    setInlineError(check.error);
    showToast(check.error, "warning");
    els.urlInput.focus();
    return;
  }

  setInlineError("");
  hideFetchFallbackNotice();
  state.lastRequestedUrl = check.url;
  els.urlInput.value = check.url;
  toggleClearButton();
  resetPreview();
  setFetching(true);

  const candidates = getCandidateApiUrls(API_BASE_URL);
  let sawCloudBlock = false;
  let lastClassified = null;
  let lastStatus = 0;

  try {
    for (let idx = 0; idx < candidates.length; idx += 1) {
      const baseUrl = candidates[idx];
      if (idx > 0) {
        els.fetchLabel.textContent = "Trying backup…";
      }

      try {
        const response = await fetchWithTimeout(
          `${baseUrl}/api/info`,
          {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ url: check.url }),
          },
          INFO_TIMEOUT_MS
        );

        if (!response.ok) {
          const errPayload = await extractErrorPayload(
            response,
            `Could not fetch video info (HTTP ${response.status}).`
          );
          const classified = classifyApiError(
            response.status,
            errPayload.detail,
            errPayload.detail,
            errPayload.errorCode
          );
          lastClassified = classified;
          lastStatus = response.status;
          if (isBotOrCloudBlock(response.status, classified.errorCode, classified.message)) {
            sawCloudBlock = true;
          }

          if (
            idx < candidates.length - 1 &&
            shouldTryFallback(response.status, classified.errorCode, false)
          ) {
            continue;
          }
          break;
        }

        const rawData = await response.json();
        state.activeApiBaseUrl = baseUrl;
        renderPreview(normalizeInfoPayload(rawData, check.url, check.isShort), check.isShort);
        showToast(
          idx > 0
            ? "Preview loaded via backup server. Pick a format to download."
            : "Preview loaded. Pick a format to download.",
          "success",
          3200
        );
        return;
      } catch (error) {
        const netErr = classifyNetworkError(error);
        lastStatus = 0;
        lastClassified = {
          statusLabel: netErr.statusLabel,
          errorCode: error?.name === "AbortError" ? "NETWORK_TIMEOUT" : "NETWORK_ERROR",
          message: netErr.message,
          toastType: "error",
        };
        if (idx < candidates.length - 1 && shouldTryFallback(0, lastClassified.errorCode, true)) {
          continue;
        }
        break;
      }
    }

    // All eligible endpoints failed (tried once each, no retry loop).
    if (sawCloudBlock) {
      showFetchFallbackNotice(CLOUD_BLOCK_TITLE, CLOUD_BLOCK_MESSAGE);
      showToast(CLOUD_BLOCK_MESSAGE, "warning", 6500);
      return;
    }

    const finalErr = lastClassified || {
      statusLabel: "Request failed",
      errorCode: "EXTRACTION_FAILED",
      message: "Could not fetch video info from any configured endpoint.",
      toastType: "error",
    };

    if (lastStatus === 400 || lastStatus === 422) {
      setInlineError(finalErr.message);
      showToast(finalErr.message, finalErr.toastType, 5500);
    } else {
      showFetchFallbackNotice(
        finalErr.statusLabel,
        `${finalErr.message} You can copy the link to use with a local MediaMint backend or another tool.`
      );
      showToast(finalErr.message, finalErr.toastType, 6000);
    }
  } finally {
    setFetching(false);
  }
}

function scheduleNextPoll(
  jobId,
  progressUrl,
  mediaType,
  presetId,
  formatTag,
  token,
  activeBaseUrl,
  remainingFallbacks
) {
  state.pollTimer = window.setTimeout(
    () =>
      pollJobProgress(
        jobId,
        progressUrl,
        mediaType,
        presetId,
        formatTag,
        token,
        activeBaseUrl,
        remainingFallbacks
      ),
    POLL_INTERVAL_MS
  );
}

async function pollJobProgress(
  jobId,
  progressUrl,
  mediaType,
  presetId,
  formatTag,
  token,
  activeBaseUrl,
  remainingFallbacks
) {
  if (token !== state.pollToken) return;

  const endpoint = resolveApiUrl(progressUrl, activeBaseUrl);

  try {
    const response = await fetchWithTimeout(endpoint, { method: "GET" }, PROGRESS_TIMEOUT_MS);
    if (token !== state.pollToken) return;

    if (!response.ok) {
      const errPayload = await extractErrorPayload(
        response,
        `Progress check failed (HTTP ${response.status}).`
      );
      const classified = classifyApiError(
        response.status,
        errPayload.detail,
        errPayload.detail,
        errPayload.errorCode
      );
      const cloudBlocked = isBotOrCloudBlock(
        response.status,
        classified.errorCode,
        classified.message
      );
      if (cloudBlocked) {
        classified.message = CLOUD_BLOCK_MESSAGE;
      }
      showDownloadFailure(
        presetId,
        classified,
        formatTag,
        errPayload.suggestedQuality,
        cloudBlocked
      );
      stopPolling();
      setDownloading(false);
      return;
    }

    state.consecutivePollErrors = 0;
    const progress = await response.json();
    if (token !== state.pollToken) return;

    const status = String(progress.status || "").toLowerCase();
    const isDirect = progress.mode === "direct_stream";

    if (status === "queued" || status === "preparing") {
      setProgress({
        status: "Resolving stream…",
        detail: "Checking best usable stream & fallback path…",
        mode: "indeterminate",
        badgeText: "Preparing…",
        formatTag,
      });
      scheduleNextPoll(
        jobId,
        progressUrl,
        mediaType,
        presetId,
        formatTag,
        token,
        activeBaseUrl,
        remainingFallbacks
      );
      return;
    }

    if (status === "downloading") {
      setProgress({
        status: mediaType === "audio" ? "Preparing audio…" : "Preparing video…",
        detail: "Buffering stream for merge — browser download will start next.",
        mode: "indeterminate",
        badgeText: "Preparing…",
        formatTag,
      });
      scheduleNextPoll(
        jobId,
        progressUrl,
        mediaType,
        presetId,
        formatTag,
        token,
        activeBaseUrl,
        remainingFallbacks
      );
      return;
    }

    if (status === "processing") {
      setProgress({
        status: mediaType === "audio" ? "Converting to MP3…" : "Merging video & audio…",
        detail: "Finishing with ffmpeg — handing off to browser shortly.",
        mode: "indeterminate",
        badgeText: "Finalizing…",
        formatTag,
      });
      scheduleNextPoll(
        jobId,
        progressUrl,
        mediaType,
        presetId,
        formatTag,
        token,
        activeBaseUrl,
        remainingFallbacks
      );
      return;
    }

    if (status === "completed") {
      const fileUrl = resolveApiUrl(progress.download_url || `/api/file/${jobId}`, activeBaseUrl);
      const filename = progress.filename || `MediaMint.${mediaType === "audio" ? "mp3" : "mp4"}`;
      const sizeText = formatBytes(progress.content_length || progress.total_bytes);
      setProgress({
        percent: 100,
        status: isDirect ? "Streaming to browser Downloads" : "Download started",
        detail: sizeText ? `${filename} (${sizeText})` : filename,
        mode: "complete",
        badgeText: "Started",
        formatTag,
        downloadUrl: fileUrl,
        filename,
      });
      stopPolling();
      setDownloading(false);
      triggerFileDownload(fileUrl, filename, activeBaseUrl);
      showToast(`Download started: ${filename}`, "success", 4500);
      return;
    }

    if (status === "failed") {
      const classified = classifyApiError(
        500,
        progress.error || "Download failed.",
        "Download failed.",
        progress.error_code || null
      );
      const cloudBlocked = isBotOrCloudBlock(500, classified.errorCode, classified.message);

      // Fail over cleanly to the next configured endpoint once on BOT_CHECK / 403.
      if (cloudBlocked && remainingFallbacks.length > 0) {
        const preset = getAllPresets().find((p) => p.id === presetId) || getSelectedPreset();
        await attemptDownloadOnCandidates(remainingFallbacks, preset, mediaType, formatTag, token, true);
        return;
      }

      if (cloudBlocked) {
        classified.statusLabel = CLOUD_BLOCK_TITLE;
        classified.message = CLOUD_BLOCK_MESSAGE;
      }
      showDownloadFailure(
        presetId,
        classified,
        formatTag,
        progress.suggested_quality || null,
        cloudBlocked
      );
      stopPolling();
      setDownloading(false);
      return;
    }

    scheduleNextPoll(
      jobId,
      progressUrl,
      mediaType,
      presetId,
      formatTag,
      token,
      activeBaseUrl,
      remainingFallbacks
    );
  } catch (error) {
    if (token !== state.pollToken) return;
    state.consecutivePollErrors += 1;

    if (state.consecutivePollErrors < MAX_POLL_ERRORS) {
      setProgress({
        status: "Reconnecting…",
        detail: `Temporary network hiccup (retry ${state.consecutivePollErrors}/${MAX_POLL_ERRORS})…`,
        mode: "indeterminate",
        badgeText: "Retrying…",
        formatTag,
      });
      scheduleNextPoll(
        jobId,
        progressUrl,
        mediaType,
        presetId,
        formatTag,
        token,
        activeBaseUrl,
        remainingFallbacks
      );
      return;
    }

    const netErr = classifyNetworkError(error);
    showDownloadFailure(
      presetId,
      {
        statusLabel: netErr.statusLabel,
        errorCode: error?.name === "AbortError" ? "NETWORK_TIMEOUT" : "NETWORK_ERROR",
        message: netErr.message,
        toastType: "error",
      },
      formatTag,
      null,
      true
    );
    stopPolling();
    setDownloading(false);
  }
}

async function attemptDownloadOnCandidates(
  candidates,
  preset,
  mediaType,
  formatTag,
  requestToken,
  priorCloudBlock = false
) {
  let sawCloudBlock = priorCloudBlock;
  let lastClassified = null;
  let lastSuggestedQuality = null;

  for (let idx = 0; idx < candidates.length; idx += 1) {
    if (requestToken !== state.pollToken) return;
    const baseUrl = candidates[idx];
    const remainingFallbacks = candidates.slice(idx + 1);

    if (idx > 0 || priorCloudBlock) {
      setProgress({
        status: "Trying backup server…",
        detail: `Primary blocked or unavailable — requesting ${formatTag} via fallback…`,
        mode: "indeterminate",
        badgeText: "Fallback…",
        formatTag,
      });
    }

    try {
      const response = await fetchWithTimeout(
        `${baseUrl}/api/download`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            url: state.media.url,
            type: mediaType,
            quality: preset.quality,
          }),
        },
        DOWNLOAD_START_TIMEOUT_MS
      );

      if (requestToken !== state.pollToken) return;

      if (!response.ok) {
        const errPayload = await extractErrorPayload(
          response,
          `Download failed (HTTP ${response.status}).`
        );
        const classified = classifyApiError(
          response.status,
          errPayload.detail,
          errPayload.detail,
          errPayload.errorCode
        );
        lastClassified = classified;
        lastSuggestedQuality = errPayload.suggestedQuality;
        if (isBotOrCloudBlock(response.status, classified.errorCode, classified.message)) {
          sawCloudBlock = true;
        }
        if (
          remainingFallbacks.length > 0 &&
          shouldTryFallback(response.status, classified.errorCode, false)
        ) {
          continue;
        }
        break;
      }

      const payload = await response.json();
      if (requestToken !== state.pollToken) return;

      state.activeApiBaseUrl = baseUrl;

      // Support async MediaMint job responses AND direct-URL fallback responses.
      if (payload?.job_id) {
        const progressUrl = payload.progress_url || `/api/progress/${payload.job_id}`;
        scheduleNextPoll(
          payload.job_id,
          progressUrl,
          mediaType,
          preset.id,
          formatTag,
          requestToken,
          baseUrl,
          remainingFallbacks
        );
        return;
      }

      const directHref = payload?.download_url || payload?.file_url || payload?.url;
      if (typeof directHref === "string" && directHref.trim()) {
        const fileUrl = resolveApiUrl(directHref.trim(), baseUrl);
        const filename = payload.filename || `MediaMint.${mediaType === "audio" ? "mp3" : "mp4"}`;
        setProgress({
          percent: 100,
          status: "Download started",
          detail: filename,
          mode: "complete",
          badgeText: "Started",
          formatTag,
          downloadUrl: fileUrl,
          filename,
        });
        setDownloading(false);
        triggerFileDownload(fileUrl, filename, baseUrl);
        showToast(`Download started: ${filename}`, "success", 4500);
        return;
      }

      throw new Error("Server did not return a download job ID or file URL.");
    } catch (error) {
      if (requestToken !== state.pollToken) return;
      const isNetwork = error?.name === "AbortError" || error instanceof TypeError;
      lastClassified = isNetwork
        ? {
            statusLabel: classifyNetworkError(error).statusLabel,
            errorCode: error?.name === "AbortError" ? "NETWORK_TIMEOUT" : "NETWORK_ERROR",
            message: classifyNetworkError(error).message,
            toastType: "error",
          }
        : {
            statusLabel: "Download error",
            errorCode: "EXTRACTION_FAILED",
            message: error?.message || "Could not start download.",
            toastType: "error",
          };
      if (remainingFallbacks.length > 0 && shouldTryFallback(0, lastClassified.errorCode, isNetwork)) {
        continue;
      }
      break;
    }
  }

  if (sawCloudBlock) {
    showDownloadFailure(
      preset.id,
      {
        statusLabel: CLOUD_BLOCK_TITLE,
        errorCode: "BOT_CHECK",
        message: CLOUD_BLOCK_MESSAGE,
        toastType: "warning",
      },
      formatTag,
      lastSuggestedQuality,
      true
    );
  } else {
    const finalErr = lastClassified || {
      statusLabel: "Download failed",
      errorCode: "EXTRACTION_FAILED",
      message: "Could not start download from any configured endpoint.",
      toastType: "error",
    };
    const showCopy =
      finalErr.errorCode === "NETWORK_ERROR" ||
      finalErr.errorCode === "NETWORK_TIMEOUT" ||
      finalErr.errorCode === "BOT_CHECK";
    showDownloadFailure(preset.id, finalErr, formatTag, lastSuggestedQuality, showCopy);
  }
  setDownloading(false);
}

async function handleDownload() {
  if (!state.media || state.isDownloading) return;

  const preset = getSelectedPreset();
  if (!isPresetAvailable(preset.id)) {
    const suggested = pickSuggestedPreset(preset.id, null);
    showDownloadFailure(
      preset.id,
      {
        statusLabel: "Quality unavailable",
        errorCode: "FORMAT_UNAVAILABLE",
        message: `${preset.quality} is not available for this video.`,
        toastType: "warning",
      },
      `${preset.quality} ${preset.ext}`,
      suggested?.quality || null
    );
    return;
  }

  const mediaType = preset.ext === "MP3" ? "audio" : "video";
  const formatTag = `${preset.quality} ${preset.ext}`;

  stopPolling();
  const requestToken = state.pollToken;
  setDownloading(true);
  setProgress({
    status: "Resolving stream…",
    detail: `Requesting ${formatTag} from server…`,
    mode: "indeterminate",
    badgeText: "Preparing…",
    formatTag,
  });

  const candidates = getCandidateApiUrls(state.activeApiBaseUrl || API_BASE_URL);
  await attemptDownloadOnCandidates(candidates, preset, mediaType, formatTag, requestToken, false);
}

function handleRetrySuggested() {
  const suggestedId = state.lastSuggestedPresetId;
  if (!suggestedId) return;
  const preset = getAllPresets().find((p) => p.id === suggestedId);
  if (!preset) return;
  const targetTab = preset.ext === "MP3" ? "audio" : "video";
  switchTab(targetTab);
  selectFormat(preset.id);
  handleDownload();
}

/* ---------- Clipboard Paste & Input UX ---------- */

async function handlePasteClick() {
  if (!navigator.clipboard || typeof navigator.clipboard.readText !== "function") {
    showToast("Clipboard access isn't available here. Press Ctrl+V to paste.", "warning");
    els.urlInput.focus();
    return;
  }

  try {
    const text = (await navigator.clipboard.readText()).trim();
    if (!text) {
      showToast("Your clipboard is empty.", "warning", 3000);
      return;
    }
    els.urlInput.value = text;
    toggleClearButton();
    setInlineError("");
    els.urlInput.focus();

    const check = parseYouTubeUrl(text);
    if (check.valid) {
      showToast(
        check.isShort ? "Shorts URL pasted — click Fetch!" : "Video URL pasted — click Fetch!",
        "success",
        2600
      );
    } else {
      showToast("Text pasted. Double-check that it's a YouTube URL.", "info", 3200);
    }
  } catch {
    showToast("Clipboard permission denied. Press Ctrl+V inside the input box.", "warning", 4200);
    els.urlInput.focus();
  }
}

function toggleClearButton() {
  els.clearBtn.classList.toggle("hidden", els.urlInput.value.trim().length === 0);
}

/* ---------- Initialization ---------- */

function bindEvents() {
  els.form.addEventListener("submit", handleFetch);

  els.urlInput.addEventListener("input", () => {
    toggleClearButton();
    if (!els.inlineError.classList.contains("hidden")) {
      setInlineError("");
    }
  });

  els.clearBtn.addEventListener("click", () => {
    els.urlInput.value = "";
    toggleClearButton();
    setInlineError("");
    els.urlInput.focus();
  });

  els.pasteBtn.addEventListener("click", handlePasteClick);
  els.resetPreviewBtn.addEventListener("click", resetPreview);

  els.tabVideo.addEventListener("click", () => switchTab("video"));
  els.tabAudio.addEventListener("click", () => switchTab("audio"));

  [els.tabVideo, els.tabAudio].forEach((tab) => {
    tab.addEventListener("keydown", (event) => {
      if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
        event.preventDefault();
        const nextTab = state.activeTab === "video" ? "audio" : "video";
        switchTab(nextTab);
        (nextTab === "video" ? els.tabVideo : els.tabAudio).focus();
      }
    });
  });

  els.downloadBtn.addEventListener("click", handleDownload);
  els.retrySuggestionBtn.addEventListener("click", handleRetrySuggested);
  els.retrySameBtn.addEventListener("click", handleDownload);
  els.copyLinkBtn.addEventListener("click", copyCurrentLink);
  els.fetchFallbackCopyBtn.addEventListener("click", copyCurrentLink);
  els.fetchFallbackDismissBtn.addEventListener("click", hideFetchFallbackNotice);
  window.addEventListener("beforeunload", stopPolling);
}

function init() {
  cacheElements();
  ensureLogoFallback();
  renderFormats();
  toggleClearButton();
  bindEvents();
}

document.addEventListener("DOMContentLoaded", init);

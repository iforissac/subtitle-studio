(() => {
  const $ = (id) => document.getElementById(id);

  const state = {
    pin: localStorage.getItem("subtitle_studio_pin") || "",
    config: null,
    file: null,
    jobId: null,
    job: null,
    cues: [],
    previewCueIdx: 0,
    options: {
      language: "yue",
      target_script: "trad",
      bilingual: false,
      auto_highlight: true,
    },
    render: {
      style_id: "songti_editorial",
      position: "bottom",
      size_key: "md",
      highlight_color: "gold",
    },
  };

  function authHeaders(extra = {}) {
    const h = { ...extra };
    if (state.pin) h["X-Access-Pin"] = state.pin;
    return h;
  }

  function withPin(url) {
    if (!state.pin) return url;
    const sep = url.includes("?") ? "&" : "?";
    return `${url}${sep}pin=${encodeURIComponent(state.pin)}`;
  }

  async function api(url, opts = {}) {
    const res = await fetch(url, {
      ...opts,
      headers: authHeaders(opts.headers || {}),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `請求失敗 (${res.status})`);
    return data;
  }

  function fmtTime(ms) {
    const s = Math.floor(ms / 1000);
    const m = Math.floor(s / 60);
    const rem = (ms % 1000) / 1000;
    const sec = (s % 60 + rem).toFixed(1).padStart(4, "0");
    return `${String(m).padStart(2, "0")}:${sec}`;
  }

  function fmtSize(bytes) {
    if (!bytes) return "";
    const mb = bytes / (1024 * 1024);
    return `${mb.toFixed(1)} MB`;
  }

  function showStep(step) {
    $("stepUpload").classList.toggle("hidden", step !== "upload");
    $("stepEdit").classList.toggle("hidden", step !== "edit");
    $("stepDone").classList.toggle("hidden", step !== "done");
    window.scrollTo({ top: 0, behavior: "smooth" });
  }

  async function init() {
    // Only show admin ⚙️ button on local Mac (localhost / 127.0.0.1)
    const host = window.location.hostname;
    if (host === "localhost" || host === "127.0.0.1") {
      $("btnSettings").classList.remove("hidden");
    }
    try {
      const cfg = await api("/api/config");
      state.config = cfg;
      updateLlmBadge(cfg.has_llm_key, cfg.llm_provider);
      renderStyleControls(cfg);
      renderProviderSelect(cfg);

      if (cfg.pin_required && !cfg.authenticated) {
        $("pinOverlay").classList.remove("hidden");
      } else {
        $("pinOverlay").classList.add("hidden");
      }
    } catch (e) {
      $("uploadError").textContent = `連線失敗：${e.message}`;
      $("uploadError").classList.remove("hidden");
    }
  }

  function updateLlmBadge(hasKey, provider) {
    const b = $("geminiBadge");
    if (hasKey) {
      b.textContent = `AI 潤飾已啟用 (${provider || "API"})`;
      b.className = "badge-pill ok";
    } else {
      b.textContent = "本機模式（未填 API Key）";
      b.className = "badge-pill warn";
    }
  }

  function renderProviderSelect(cfg) {
    const sel = $("selectProvider");
    if (!sel) return;
    sel.innerHTML = "";
    Object.entries(cfg.providers || {}).forEach(([id, info]) => {
      const opt = document.createElement("option");
      opt.value = id;
      opt.textContent = info.label;
      if (id === cfg.llm_provider) opt.selected = true;
      sel.appendChild(opt);
    });
  }

  function renderStyleControls(cfg) {
    const grid = $("styleGrid");
    grid.innerHTML = "";
    Object.entries(cfg.styles || {}).forEach(([id, info]) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `style-card${state.render.style_id === id ? " active" : ""}`;
      btn.innerHTML = `<div class="style-name">${info.label}</div><div class="style-desc">${info.desc}</div>`;
      btn.onclick = () => {
        state.render.style_id = id;
        grid.querySelectorAll(".style-card").forEach((el) => el.classList.remove("active"));
        btn.classList.add("active");
        refreshPreview();
      };
      grid.appendChild(btn);
    });

    const dots = $("colorDots");
    dots.innerHTML = "";
    Object.entries(cfg.highlight_colors || {}).forEach(([key, hex]) => {
      const dot = document.createElement("button");
      dot.type = "button";
      dot.className = `color-dot${state.render.highlight_color === key ? " active" : ""}`;
      dot.style.background = hex;
      dot.title = key;
      dot.onclick = () => {
        state.render.highlight_color = key;
        dots.querySelectorAll(".color-dot").forEach((el) => el.classList.remove("active"));
        dot.classList.add("active");
        refreshPreview();
      };
      dots.appendChild(dot);
    });
  }

  // Segmented buttons
  document.querySelectorAll(".seg").forEach((seg) => {
    const group = seg.dataset.group;
    seg.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        seg.querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const val = btn.dataset.val;
        if (group === "language" || group === "target_script") {
          state.options[group] = val;
        } else {
          state.render[group] = val;
          refreshPreview();
        }
      });
    });
  });

  // File picker
  $("fileInput").addEventListener("change", (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    state.file = f;
    $("uploadBox").classList.add("has-file");
    $("uploadMain").textContent = f.name;
    $("uploadSub").textContent = `檔案大小 ${fmtSize(f.size)}・點擊可重新選擇`;
    $("btnStart").disabled = false;
    $("uploadError").classList.add("hidden");
  });

  // Upload + Transcribe
  $("btnStart").addEventListener("click", async () => {
    if (!state.file) return;
    $("btnStart").disabled = true;
    $("uploadError").classList.add("hidden");
    $("uploadProgressWrap").classList.remove("hidden");
    $("uploadProgressBar").classList.remove("indeterminate");
    $("uploadProgressBar").style.width = "0%";
    $("uploadProgressText").textContent = "正在上傳檔案到 Mac… 0%";

    try {
      const uploaded = await uploadBinary(state.file, (pct) => {
        $("uploadProgressBar").style.width = `${pct}%`;
        $("uploadProgressText").textContent = `正在上傳檔案到 Mac… ${pct}%`;
      });

      state.jobId = uploaded.id;
      state.job = uploaded;
      $("uploadProgressBar").classList.add("indeterminate");
      $("uploadProgressText").textContent = "上傳完成！正在辨識語音與對齊時間軸…";

      state.options.bilingual = $("optBilingual").checked;
      state.options.auto_highlight = $("optHighlight").checked;

      await api(`/api/jobs/${state.jobId}/transcribe`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ...state.options,
          reference_script: $("refScript").value || "",
        }),
      });

      await pollJob("ready", (job) => {
        $("uploadProgressText").textContent = job.progress_text || "處理中…";
      });

      enterEditStep();
    } catch (e) {
      $("uploadError").textContent = e.message;
      $("uploadError").classList.remove("hidden");
      $("uploadProgressWrap").classList.add("hidden");
      $("btnStart").disabled = false;
    }
  });

  function uploadBinary(file, onProgress) {
    return new Promise((resolve, reject) => {
      const xhr = new XMLHttpRequest();
      xhr.open("POST", `/api/upload?filename=${encodeURIComponent(file.name)}`);
      if (state.pin) xhr.setRequestHeader("X-Access-Pin", state.pin);
      xhr.upload.onprogress = (ev) => {
        if (ev.lengthComputable) onProgress(Math.round((ev.loaded / ev.total) * 100));
      };
      xhr.onload = () => {
        try {
          const data = JSON.parse(xhr.responseText || "{}");
          if (xhr.status >= 200 && xhr.status < 300) resolve(data);
          else reject(new Error(data.error || `上傳失敗 (${xhr.status})`));
        } catch {
          reject(new Error("伺服器回應格式異常"));
        }
      };
      xhr.onerror = () => reject(new Error("上傳中斷，請檢查網路連線"));
      xhr.send(file);
    });
  }

  async function pollJob(targetStatus, onTick, intervalMs = 1200) {
    while (true) {
      const job = await api(`/api/jobs/${state.jobId}`);
      state.job = job;
      if (onTick) onTick(job);
      if (job.status === targetStatus) return job;
      if (job.status === "error") throw new Error(job.error || "處理過程發生錯誤");
      if (targetStatus === "done" && job.status === "ready" && job.error) {
        throw new Error(job.error);
      }
      await new Promise((r) => setTimeout(r, intervalMs));
    }
  }

  function enterEditStep() {
    $("uploadProgressWrap").classList.add("hidden");
    $("btnStart").disabled = false;
    state.cues = state.job.cues || [];
    state.previewCueIdx = Math.min(1, Math.max(0, state.cues.length - 1));

    $("cueCountBadge").textContent = `${state.cues.length} 條`;
    $("polishNote").textContent = state.job.polish_note || "提示：把想要變色的重點詞用 {詞語} 包起來即可上色。";
    $("editError").classList.add("hidden");

    const hasVideo = Boolean(state.job.media?.has_video);
    $("btnBurn").disabled = !hasVideo;
    $("btnBurn").textContent = hasVideo ? "一鍵燒進 MP4 影片" : "純音訊檔（請直接下載 .SRT）";

    renderCueList();
    showStep("edit");
    if (hasVideo) {
      refreshPreview();
    } else {
      $("previewStage").innerHTML = `<div class="preview-hint">這是一支純音訊檔，微調完字幕後可直接下載 .SRT</div>`;
    }
  }

  function renderCueList() {
    const list = $("cueList");
    list.innerHTML = "";
    const bilingual = Boolean(state.options.bilingual);

    state.cues.forEach((c, idx) => {
      const div = document.createElement("div");
      div.className = "cue-item";
      const hasVideo = Boolean(state.job?.media?.has_video);
      div.innerHTML = `
        <div class="cue-meta">
          <span>#${idx + 1} · ${fmtTime(c.start_ms)} – ${fmtTime(c.end_ms)}</span>
          ${hasVideo ? `<button type="button" class="mini-btn" data-preview="${idx}">預覽這句</button>` : ""}
        </div>
        <input type="text" class="cue-zh" data-idx="${idx}" value="${escapeAttr(c.text || "")}" />
        ${bilingual ? `<input type="text" class="cue-en" data-idx="${idx}" placeholder="English subtitle" value="${escapeAttr(c.en || "")}" />` : ""}
      `;
      list.appendChild(div);
    });

    list.querySelectorAll(".cue-zh").forEach((inp) => {
      inp.addEventListener("input", (e) => {
        state.cues[Number(e.target.dataset.idx)].text = e.target.value;
      });
    });
    list.querySelectorAll(".cue-en").forEach((inp) => {
      inp.addEventListener("input", (e) => {
        state.cues[Number(e.target.dataset.idx)].en = e.target.value;
      });
    });
    list.querySelectorAll("[data-preview]").forEach((btn) => {
      btn.addEventListener("click", (e) => {
        state.previewCueIdx = Number(e.target.dataset.preview);
        refreshPreview();
        window.scrollTo({ top: 0, behavior: "smooth" });
      });
    });
  }

  function escapeAttr(s) {
    return String(s).replace(/&/g, "&amp;").replace(/"/g, "&quot;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
  }

  let previewTimer = null;
  function refreshPreview() {
    if (!state.jobId || !state.job?.media?.has_video) return;
    clearTimeout(previewTimer);
    previewTimer = setTimeout(async () => {
      try {
        $("previewStage").innerHTML = `<div class="preview-hint">更新畫面預覽中…</div>`;
        const data = await api(`/api/jobs/${state.jobId}/preview`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            cues: state.cues,
            bilingual: state.options.bilingual,
            cue_index: state.previewCueIdx,
            ...state.render,
          }),
        });
        $("previewStage").innerHTML = `<img src="${withPin(data.preview_url)}" alt="字幕效果預覽" />`;
      } catch (e) {
        $("previewStage").innerHTML = `<div class="preview-hint">預覽載入失敗：${e.message}</div>`;
      }
    }, 120);
  }

  $("btnRefreshPreview").addEventListener("click", () => refreshPreview());

  $("btnSaveSrt").addEventListener("click", async () => {
    try {
      await api(`/api/jobs/${state.jobId}/cues`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cues: state.cues, bilingual: state.options.bilingual }),
      });
      window.location.href = withPin(`/api/jobs/${state.jobId}/download-srt`);
    } catch (e) {
      $("editError").textContent = e.message;
      $("editError").classList.remove("hidden");
    }
  });

  $("btnBurn").addEventListener("click", async () => {
    $("btnBurn").disabled = true;
    $("editError").classList.add("hidden");
    $("burnProgressWrap").classList.remove("hidden");
    $("burnProgressText").textContent = "正在準備燒錄高畫質 MP4…";
    $("burnProgressPct").textContent = "0%";
    $("burnProgressBar").style.width = "0%";

    try {
      await api(`/api/jobs/${state.jobId}/burn`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          cues: state.cues,
          bilingual: state.options.bilingual,
          ...state.render,
        }),
      });

      const doneJob = await pollJob("done", (job) => {
        const pct = typeof job.burn_progress === "number" ? job.burn_progress : 0;
        $("burnProgressText").textContent = job.progress_text || `正在燒錄高畫質 MP4…`;
        $("burnProgressPct").textContent = `${pct}%`;
        $("burnProgressBar").style.width = `${pct}%`;
      }, 600);

      $("burnProgressWrap").classList.add("hidden");
      $("btnBurn").disabled = false;

      $("outSizeBadge").textContent = fmtSize(doneJob.output_size);
      $("doneVideo").src = withPin(`/api/jobs/${state.jobId}/stream-mp4?t=${Date.now()}`);
      $("linkDownloadMp4").href = withPin(`/api/jobs/${state.jobId}/download-mp4`);
      $("linkDownloadSrt").href = withPin(`/api/jobs/${state.jobId}/download-srt`);
      showStep("done");
    } catch (e) {
      $("editError").textContent = e.message;
      $("editError").classList.remove("hidden");
      $("burnProgressWrap").classList.add("hidden");
      $("btnBurn").disabled = false;
    }
  });

  $("btnBackUpload").addEventListener("click", () => showStep("upload"));
  $("btnEditAgain").addEventListener("click", () => {
    $("doneVideo").pause();
    showStep("edit");
  });
  $("btnNewJob").addEventListener("click", () => {
    $("doneVideo").pause();
    state.file = null;
    $("fileInput").value = "";
    $("uploadBox").classList.remove("has-file");
    $("uploadMain").textContent = "點這裡從相簿選影片";
    $("uploadSub").textContent = "支援 MP4 / MOV / MP3（畫質無損、無浮水印）";
    $("btnStart").disabled = true;
    showStep("upload");
  });

  // PIN lock
  $("btnPinSubmit").addEventListener("click", async () => {
    const pin = $("pinInput").value.trim();
    try {
      await api("/api/verify-pin", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ pin }),
      });
      state.pin = pin;
      localStorage.setItem("subtitle_studio_pin", pin);
      $("pinError").classList.add("hidden");
      $("pinOverlay").classList.add("hidden");
      init();
    } catch {
      $("pinError").classList.remove("hidden");
    }
  });

  // Settings modal
  $("btnSettings").addEventListener("click", () => {
    $("settingsMsg").classList.add("hidden");
    $("settingsOverlay").classList.remove("hidden");
  });
  $("btnSettingsClose").addEventListener("click", () => {
    $("settingsOverlay").classList.add("hidden");
  });
  $("btnSettingsSave").addEventListener("click", async () => {
    try {
      const payload = { llm_provider: $("selectProvider").value };
      const key = $("inputApiKey").value.trim();
      const pin = $("inputAccessPin").value.trim();
      if (key) payload.llm_api_key = key;
      if ($("inputAccessPin").value !== "") payload.access_pin = pin;

      const res = await api("/api/settings", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      if (pin) {
        state.pin = pin;
        localStorage.setItem("subtitle_studio_pin", pin);
      }
      updateLlmBadge(res.has_llm_key, res.llm_provider);
      $("inputApiKey").value = "";
      $("settingsMsg").textContent = "設定已儲存並立即生效！";
      $("settingsMsg").classList.remove("hidden");
    } catch (e) {
      $("settingsMsg").textContent = `儲存失敗：${e.message}`;
      $("settingsMsg").classList.remove("hidden");
    }
  });

  init();
})();

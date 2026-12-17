/* ==========================================================================
   Lumo (咯莫) v2.0 — 现代桌面工作台前端控制器 (SSE 实时流 + 全功能绑定)
   ========================================================================== */
(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (m) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));

  const S = {
    meta: null,
    state: null,
    selectedDevId: "",
    activeTab: "devices",
    logCount: 0,
    memData: { nodes: [], edges: [], reminders: [] },
    starPositions: [],
    selectedMemId: null,
    pendingConfirmId: "",
    camActive: false,
    camImgBusy: false,
  };

  async function apiGet(path) {
    const r = await fetch(path, { cache: "no-store" });
    return await r.json();
  }
  async function apiPost(path, data = {}) {
    const r = await fetch(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    });
    return await r.json();
  }

  function showToast(title, message) {
    const box = $("toast-stack");
    const el = document.createElement("div");
    el.className = "toast";
    el.innerHTML = `<div class="toast-t">${esc(title)}</div><div class="toast-m">${esc(message)}</div>`;
    box.appendChild(el);
    setTimeout(() => { el.style.opacity = "0"; setTimeout(() => el.remove(), 240); }, 4200);
  }

  function openModal(id) { $(id).classList.add("open"); }
  function closeModal(id) { $(id).classList.remove("open"); }

  /* ---------------- Theme Toggle ---------------- */
  function initTheme() {
    const saved = localStorage.getItem("lumo_theme") || "light";
    if (saved === "dark") document.body.classList.add("dark");
    $("lbl-theme").textContent = document.body.classList.contains("dark") ? "月光浅色" : "星夜深色";
    $("btn-theme").onclick = () => {
      document.body.classList.toggle("dark");
      const isDark = document.body.classList.contains("dark");
      localStorage.setItem("lumo_theme", isDark ? "dark" : "light");
      $("lbl-theme").textContent = isDark ? "月光浅色" : "星夜深色";
      drawStarGraph();
    };
  }

  function updateVisorMood(mode, moodText) {
    const bar = $("lumo-visor-bar");
    const lbl = $("lumo-visor-mood");
    if (!bar || !lbl) return;
    bar.className = `visor-bar ${mode || "offline"}`;
    lbl.textContent = moodText || "休眠待机中";
  }

  /* ---------------- Navigation ---------------- */
  const TAB_TITLES = {
    devices: "设备与控屏",
    voice: "AI 语音与识物",
    camera: "摄像头实时眼",
    memory: "记忆星图与提醒",
    pc: "读屏与控电脑",
  };
  function switchTab(tab) {
    const prevTab = S.activeTab;
    S.activeTab = tab;
    $("page-title").textContent = TAB_TITLES[tab] || "Lumo";
    document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
    document.querySelectorAll(".panel").forEach((p) => p.classList.toggle("active", p.id === `tab-${tab}`));
    // 离开摄像头页时自动暂停拉流，避免后台持续占用 ESP32-S3 Wi-Fi/CPU 资源
    if (prevTab === "camera" && tab !== "camera" && S.camActive) {
      S.camActive = false;
      $("btn-cam-toggle").textContent = "开启实时画面";
      $("cam-fps-pill").textContent = "IDLE · 0 FPS";
      apiPost("/api/camera/stream", { enabled: false }).catch(() => {});
    }
    if (tab === "voice" && !S.aiModelFetchSig) fetchAiModels(false);
    if (tab === "memory") loadMemory();
    if (tab === "pc") { loadWindows(); probeGpu(); }
  }

  /* ---------------- Renderers ---------------- */
  function renderDevices(devs) {
    const tbody = $("dev-tbody");
    if (!devs || !devs.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="empty-cell">暂未发现设备 — 请确认小板已开机，或点击右上角「扫描蓝牙」/「+ 手动 IP」</td></tr>`;
      updateSidebarStatus(null);
      return;
    }
    if (!S.selectedDevId || !devs.some((d) => d.id === S.selectedDevId)) {
      const prim = devs.find((d) => d.is_primary) || devs[0];
      S.selectedDevId = prim.id;
    }
    const activeDev = devs.find((d) => d.wifi_live) || devs.find((d) => d.ble_live) || devs[0];
    updateSidebarStatus(activeDev);

    tbody.innerHTML = devs.map((d) => {
      const cls = d.wifi_live ? "ok" : (d.ble_live ? "warn" : "");
      const addrStr = [d.ip, d.ble_addr ? "BLE" : ""].filter(Boolean).join(" · ") || "-";
      const sel = d.id === S.selectedDevId ? "selected" : "";
      return `
        <tr class="${sel}" data-id="${esc(d.id)}">
          <td><strong>${esc(d.name)}</strong>${d.is_primary ? ' <span class="pill warn">主设备</span>' : ""}</td>
          <td>${esc(d.wifi_ssid || "-")}</td>
          <td class="num">${esc(addrStr)}</td>
          <td>${esc(d.alias || "-")}</td>
          <td><span class="pill ${cls}">${esc(d.status)}</span></td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn btn-sm" data-act="connect" data-id="${esc(d.id)}">连接</button>
            <button class="btn btn-sm" data-act="ble" data-id="${esc(d.id)}">${d.ble_live ? "断蓝牙" : "连蓝牙"}</button>
            <button class="btn btn-ghost btn-sm" data-act="rename" data-id="${esc(d.id)}">备注</button>
            <button class="btn btn-ghost btn-sm" data-act="delete" data-id="${esc(d.id)}">删</button>
          </td>
        </tr>`;
    }).join("");

    tbody.querySelectorAll("tr[data-id]").forEach((tr) => {
      tr.onclick = (e) => {
        if (e.target.closest("button")) return;
        S.selectedDevId = tr.dataset.id;
        tbody.querySelectorAll("tr").forEach((r) => r.classList.toggle("selected", r.dataset.id === S.selectedDevId));
      };
    });
    tbody.querySelectorAll("button[data-act]").forEach((btn) => {
      btn.onclick = async () => {
        const id = btn.dataset.id;
        const act = btn.dataset.act;
        if (act === "connect") await apiPost("/api/device/connect", { id });
        else if (act === "ble") await apiPost("/api/device/ble_toggle", { id });
        else if (act === "rename") {
          const val = prompt("请输入设备备注名：");
          if (val !== null) await apiPost("/api/device/rename", { id, alias: val });
        } else if (act === "delete") {
          if (confirm("确认从列表中移除这台设备？")) await apiPost("/api/device/delete", { id });
        }
      };
    });
  }

  function updateSidebarStatus(dev) {
    const dot = $("sb-dot");
    const badge = $("lumo-live-badge");
    const lbl = $("sb-status-label");
    const sub = $("sb-status-sub");
    if (!dev) {
      dot.className = "dot offline";
      if (badge) badge.className = "lumo-live-badge";
      lbl.textContent = "等待小猫接入";
      sub.textContent = "UDP 19527 · BLE 待命";
      updateVisorMood("offline", "休眠待机中");
      return;
    }
    if (dev.wifi_live) {
      dot.className = "dot online";
      if (badge) badge.className = "lumo-live-badge online";
      lbl.textContent = dev.alias || dev.name;
      sub.textContent = `${dev.wifi_ssid || "Wi-Fi"} · ${dev.ip}`;
      updateVisorMood("happy", "在座陪伴中");
    } else if (dev.ble_live) {
      dot.className = "dot ble";
      if (badge) badge.className = "lumo-live-badge ble";
      lbl.textContent = `${dev.alias || dev.name} (蓝牙)`;
      sub.textContent = "蓝牙保底已连 · 可推送 Wi-Fi";
      updateVisorMood("happy", "蓝牙配网就绪");
    } else {
      dot.className = "dot offline";
      if (badge) badge.className = "lumo-live-badge";
      lbl.textContent = dev.alias || dev.name;
      sub.textContent = dev.status || "离线";
      updateVisorMood("offline", "等待小猫唤醒");
    }
  }

  function renderMonitors(mons) {
    const wrap = $("mon-bars");
    if (!mons || !mons.length) {
      wrap.innerHTML = `<div class="kv-k">暂未检测到支持 DDC/CI 的显示器</div>`;
      $("top-mon").textContent = "--";
      return;
    }
    $("top-mon").textContent = mons.map((m) => (m.ok ? `${m.cur}%` : "N/A")).join(" / ");
    wrap.innerHTML = mons.map((m) => `
      <div class="mon-item">
        <span class="num" style="width:72px">显示器 #${m.idx}</span>
        <div class="mon-track"><div class="mon-fill" style="width:${m.ok ? m.cur : 0}%"></div></div>
        <span class="num" style="width:42px;text-align:right">${m.ok ? m.cur + "%" : "N/A"}</span>
      </div>`).join("");
  }

  function populateAiMeta(meta, cfg) {
    const selPreset = $("sel-ai-preset");
    selPreset.innerHTML = meta.ai_presets.map((p) => `<option value="${esc(p.name)}">${esc(p.name)}</option>`).join("");
    selPreset.value = cfg.ai_preset || meta.ai_presets[0]?.name || "";
    syncAiPresetModels(selPreset.value, false);

    // 同步环境读屏独立分析服务商下拉框（首项固定为“跟随主聊天模型”）
    const selAmb = $("sel-amb-preset");
    if (selAmb) {
      selAmb.innerHTML = `<option value="">跟随主聊天模型（默认）</option>` +
        meta.ai_presets.map((p) => `<option value="${esc(p.name)}">${esc(p.name)}</option>`).join("");
      selAmb.value = cfg.ambient_ai_preset || "";
    }
    if ($("in-amb-model")) $("in-amb-model").value = cfg.ambient_ai_model || "";
    if ($("in-amb-key")) $("in-amb-key").value = cfg.ambient_ai_api_key || "";
    $("in-ai-model").value = cfg.ai_model || "";
    $("in-ai-key").value = cfg.ai_api_key || "";
    $("in-adv-ai-url").value = cfg.ai_base_url || "";

    const selTts = $("sel-tts-provider");
    selTts.innerHTML = meta.tts_providers.map((p) => `<option value="${esc(p.id)}">${esc(p.label)}</option>`).join("");
    selTts.value = cfg.tts_provider || meta.tts_providers[0]?.id || "kokoro_local";
    syncTtsVoices(selTts.value, cfg.tts_voice);
    $("in-tts-key").value = cfg.tts_api_key || "";
    $("in-adv-tts-url").value = cfg.tts_base_url || "";
    $("in-adv-tts-model").value = cfg.tts_model || "";
    $("in-adv-tts-vol").value = cfg.tts_volume ?? 0.85;
    $("sel-asr-model").value = cfg.asr_model || "small";
    $("in-wake-words").value = cfg.wake_words || "";
  }

  function setAiModelsList(models, source = "preset") {
    const uniq = [];
    const seen = new Set();
    (models || []).forEach((m) => {
      const s = String(m || "").trim();
      if (s && !seen.has(s)) {
        seen.add(s);
        uniq.push(s);
      }
    });
    S.aiModels = uniq;
    const pill = $("ai-model-cnt");
    if (pill) {
      if (uniq.length) {
        pill.textContent = source === "remote" ? `已拉取 ${uniq.length}` : `${uniq.length} 个预设`;
        pill.classList.add("show");
      } else {
        pill.classList.remove("show");
      }
    }
  }

  function renderModelDropMenu(filterText = "") {
    const menu = $("ai-model-menu");
    if (!menu) return;
    const cur = ($("in-ai-model").value || "").trim();
    const q = (filterText || "").trim().toLowerCase();
    const all = S.aiModels || [];
    const list = q ? all.filter((m) => m.toLowerCase().includes(q)) : all;
    if (!list.length) {
      menu.innerHTML = `<div class="model-drop-empty">${q ? "无匹配模型，可直接回车使用自定义名称" : "暂无可选模型，填完 Key 后点击「拉取模型」"}</div>`;
      return;
    }
    menu.innerHTML = list.slice(0, 120).map((m) => `
      <button type="button" class="model-drop-item ${m === cur ? "active" : ""}" data-model="${esc(m)}">
        <span>${esc(m)}</span>
        ${m === cur ? "<span>✓</span>" : ""}
      </button>`).join("");
    menu.querySelectorAll(".model-drop-item").forEach((btn) => {
      btn.onmousedown = (e) => {
        e.preventDefault();
        $("in-ai-model").value = btn.dataset.model || "";
        closeModelDropMenu();
      };
    });
  }

  function openModelDropMenu(filterText = "") {
    const menu = $("ai-model-menu");
    if (!menu) return;
    renderModelDropMenu(filterText);
    menu.classList.add("open");
  }

  function closeModelDropMenu() {
    const menu = $("ai-model-menu");
    if (menu) menu.classList.remove("open");
  }

  function setAiProbeMsg(text, kind = "") {
    const el = $("ai-probe-msg");
    if (!el) return;
    el.textContent = text;
    el.title = text;
    el.className = "ai-probe-msg" + (kind ? ` ${kind}` : "");
  }

  async function fetchAiModels(force = false) {
    const preset = $("sel-ai-preset").value;
    const base_url = $("in-adv-ai-url").value.trim();
    const api_key = $("in-ai-key").value.trim();
    const isLocal = /127\.0\.0\.1|localhost|0\.0\.0\.0/i.test(base_url) || /ollama/i.test(preset);
    if (!api_key && !isLocal) {
      if (force) setAiProbeMsg("请先填写 API Key 再拉取模型", "err");
      return;
    }
    const sig = `${preset}||${base_url}||${api_key}`;
    if (!force && sig === S.aiModelFetchSig) return;
    if (S.aiModelFetching) return;
    S.aiModelFetching = true;
    const btn = $("btn-fetch-models");
    if (btn) { btn.disabled = true; btn.textContent = "拉取中…"; }
    setAiProbeMsg("正在自动拉取可用模型列表…", "busy");
    try {
      const r = await apiPost("/api/ai/models", { preset, base_url, api_key });
      if (r.ok && Array.isArray(r.models) && r.models.length) {
        S.aiModelFetchSig = sig;
        setAiModelsList(r.models, "remote");
        if (!$("in-ai-model").value.trim()) $("in-ai-model").value = r.models[0];
        const msg = `✓ 已拉取 ${r.models.length} 个可用模型 (${r.latency_ms ?? 0}ms)`;
        setAiProbeMsg(msg, "ok");
        if (force) {
          openModelDropMenu("");
          showToast("模型列表已更新", `成功拉取 ${r.models.length} 个模型，点击下拉箭头即可选择`);
        }
      } else {
        if (Array.isArray(r.models) && r.models.length) setAiModelsList(r.models, "preset");
        const err = r.error || "该服务商暂不支持自动拉取模型列表";
        setAiProbeMsg(`⚠ ${err}`, "err");
        if (force) showToast("拉取模型提示", err);
      }
    } catch (e) {
      setAiProbeMsg("⚠ 拉取模型请求异常", "err");
    } finally {
      S.aiModelFetching = false;
      if (btn) { btn.disabled = false; btn.textContent = "拉取模型"; }
    }
  }

  async function testAiConnection() {
    const preset = $("sel-ai-preset").value;
    const base_url = $("in-adv-ai-url").value.trim();
    const api_key = $("in-ai-key").value.trim();
    const model = $("in-ai-model").value.trim();
    const btn = $("btn-test-ai");
    if (btn) { btn.disabled = true; btn.textContent = "测试中…"; }
    setAiProbeMsg(`正在测试 ${model || preset} 连接…`, "busy");
    try {
      const r = await apiPost("/api/ai/test_conn", { preset, base_url, api_key, model });
      if (r.ok) {
        const msg = `✅ ${r.message || `连接成功 (${r.latency_ms}ms)`}`;
        setAiProbeMsg(msg, "ok");
        showToast("大模型连接成功", msg);
      } else {
        const err = r.error || "连接失败";
        setAiProbeMsg(`❌ ${err}`, "err");
        showToast("大模型连接失败", err);
      }
    } catch (e) {
      setAiProbeMsg("❌ 测试连接请求异常", "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "测试连接"; }
    }
  }

  function syncAiPresetModels(presetName, updateFields = true) {
    const p = (S.meta?.ai_presets || []).find((x) => x.name === presetName);
    setAiModelsList(p?.models || [], "preset");
    if (updateFields && p) {
      S.aiModelFetchSig = "";
      if (p.url) $("in-adv-ai-url").value = p.url;
      if (p.models?.length) $("in-ai-model").value = p.models[0];
      const savedKeys = S.state?.cfg?.ai_provider_keys || {};
      $("in-ai-key").value = savedKeys[presetName] || "";
      if ($("in-ai-key").value.trim().length >= 8 || /ollama/i.test(presetName)) {
        fetchAiModels(false);
      } else {
        setAiProbeMsg("填完 Key 后自动拉取模型列表");
      }
    }
  }

  function syncTtsVoices(pid, preferredVoice = "") {
    const p = (S.meta?.tts_providers || []).find((x) => x.id === pid);
    const voices = p?.voices || [];
    $("sel-tts-voice").innerHTML = voices.map((v) => `<option value="${esc(v.id)}">${esc(v.label)}</option>`).join("");
    if (preferredVoice && voices.some((v) => v.id === preferredVoice)) {
      $("sel-tts-voice").value = preferredVoice;
    } else if (voices.length) {
      $("sel-tts-voice").value = voices[0].id;
    }
  }

  function applyStateToUI(st) {
    S.state = st;
    const c = st.cfg || {};

    // Topbar & devices
    $("presence-pill").textContent = st.presence_text || "等待设备连接...";
    $("top-ai-state").textContent = st.ai_connected ? "已就绪" : "待机";
    const initGaze = st.gaze_now ?? st.attention?.look_now ?? 0;
    $("top-gaze").textContent = `${initGaze}%`;
    if (st.attention && (st.attention.reason || st.attention.look_peak)) {
      $("att-strip").textContent = `实时注视: ${st.attention.look_now ?? initGaze}% (峰值 ${st.attention.look_peak ?? 0}%) · ${st.attention.reason || "在线感知中"}`;
    }
    $("ai-gw-sub").textContent = st.ai_status_text || "等待设备连入语音视觉通道...";
    $("lbl-usb-port").textContent = st.usb_port || "AUTO";
    renderDevices(st.devices);
    renderMonitors(st.monitors);

    // Segmented controls
    setSeg("seg-conn-mode", c.conn_mode || "single");
    setSeg("seg-dialog-mode", c.dialog_mode || "natural");
    setSeg("seg-screen-mode", c.screen_allow_all ? "allow_all" : "whitelist");

    // Display settings
    $("in-wifi-ssid").value = c.wifi_ssid || "";
    $("chk-autostart").checked = !!st.autostart;
    $("chk-paused").checked = !!st.paused;
    $("chk-guard-input").checked = c.guard_input !== false;
    $("sel-off-mode").value = c.off_mode || "safe_black";
    $("in-dim-sec").value = c.dim_sec ?? 30;
    $("in-off-sec").value = c.off_sec ?? 120;
    $("in-min-bright").value = c.min_bright ?? 0;

    // Voice & VP
    $("chk-ai-enabled").checked = c.ai_enabled !== false;
    if ($("chk-ai-no-think")) $("chk-ai-no-think").checked = c.ai_disable_thinking !== false;
    $("chk-vp-strict").checked = !!c.vp_strict_owner;
    $("chk-gaze-boost").checked = c.gaze_boost !== false;
    $("chk-allow-clarify").checked = c.allow_clarify !== false;
    $("in-vp-th").value = c.vp_threshold ?? 0.48;
    const vp = st.voiceprint || {};
    $("vp-engine-lbl").textContent = vp.engine || "CAM++ 神经声纹";
    $("vp-status-title").textContent = vp.enrolled ? `主人声纹：已录入 (${vp.samples} 条样本)` : "主人声纹：未录入";

    if (S.meta) populateAiMeta(S.meta, c);

    // Snapshot & Camera state
    if (st.snapshot_b64) renderSnapshot(st.snapshot_b64, st.snapshot_ts);
    S.camActive = !!st.cam_running;
    $("btn-cam-toggle").textContent = S.camActive ? "停止实时画面" : "开启实时画面";
    if (!S.camActive) $("cam-fps-pill").textContent = "IDLE · 0 FPS";

    // PC & Accel
    $("chk-screen-read").checked = !!c.screen_read_enabled;
    $("chk-pc-use").checked = !!c.computer_use_enabled;
    $("chk-l2-auto").checked = !!c.computer_l2_auto;
    $("chk-prewarm").checked = c.computer_prewarm_ocr !== false;
    $("chk-gpu-ocr").checked = !!c.computer_gpu_ocr;
    $("chk-local-vlm").checked = !!c.computer_local_vlm_enabled;
    if ($("sel-local-engine")) {
      const eng = c.computer_local_engine || "auto";
      $("sel-local-engine").value = eng;
      if ($("in-local-url")) {
        $("in-local-url").value = c.computer_local_vlm_url || "";
        $("in-local-url").style.display = eng === "custom" ? "" : "none";
      }
    }
    $("in-local-vlm").value = c.computer_local_vlm_model || "";
    $("in-max-steps").value = c.computer_visual_max_steps ?? 12;
    $("in-wl").value = (st.screen_whitelist || []).join(", ");
    $("lbl-cache-cnt").textContent = st.skill_cache_count ?? 0;

    // Ambient Screen Observer
    $("chk-amb-enabled").checked = !!c.ambient_observe_enabled;
    $("chk-amb-auto-mem").checked = c.ambient_auto_memory !== false;
    $("chk-amb-voice").checked = !!c.ambient_voice_nudge;
    $("in-amb-interval").value = c.ambient_interval_sec ?? 5;
    if ($("sel-amb-preset")) $("sel-amb-preset").value = c.ambient_ai_preset || "";
    if ($("in-amb-model")) $("in-amb-model").value = c.ambient_ai_model || "";
    if ($("in-amb-key")) $("in-amb-key").value = c.ambient_ai_api_key || "";
    setSeg("seg-amb-rem-mode", c.ambient_reminder_mode || "confirm");
    setSeg("seg-amb-vision-mode", c.ambient_vision_mode || "ocr_text");
    if (st.ambient) renderAmbient(st.ambient);

    // Initial logs & chats
    const logBody = $("log-body");
    logBody.textContent = (st.logs || []).join("\n") + (st.logs?.length ? "\n" : "");
    S.logCount = (st.logs || []).length;
    $("log-count").textContent = S.logCount;
    logBody.scrollTop = logBody.scrollHeight;

    const feed = $("chat-feed");
    feed.innerHTML = "";
    if (!st.chats || !st.chats.length) {
      feed.innerHTML = `<div class="chat-empty">直接看向 Lumo 说话，或在下方输入文字测试对话…</div>`;
    } else {
      st.chats.forEach(appendChatBubble);
    }

    if (st.pending_confirm) showConfirmModal(st.pending_confirm);
  }

  function setSeg(id, val) {
    const el = $(id);
    if (!el) return;
    el.querySelectorAll("button").forEach((b) => b.classList.toggle("active", b.dataset.val === val));
  }

  function appendLogLine(line) {
    const body = $("log-body");
    const atBottom = body.scrollHeight - body.scrollTop - body.clientHeight < 28;
    body.appendChild(document.createTextNode(line + "\n"));
    S.logCount += 1;
    $("log-count").textContent = S.logCount;
    if ($("chk-log-follow").checked && atBottom) {
      body.scrollTop = body.scrollHeight;
    }
  }

  function appendChatBubble(item) {
    const feed = $("chat-feed");
    const empty = feed.querySelector(".chat-empty");
    if (empty) empty.remove();
    const atBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 30;
    const div = document.createElement("div");
    div.className = `bubble ${item.role || "sys"}`;
    div.innerHTML = `<div>${esc(item.text)}</div><div class="bubble-ts num">${esc(item.ts || "")}</div>`;
    feed.appendChild(div);
    if (atBottom) feed.scrollTop = feed.scrollHeight;
  }

  function renderSnapshot(b64, ts, kb) {
    const img = $("snap-img");
    img.src = `data:image/jpeg;base64,${b64}`;
    img.style.display = "block";
    const ph = $("snap-stage").querySelector(".snap-placeholder");
    if (ph) ph.style.display = "none";
    $("snap-meta").textContent = `最新抓拍 ${ts || ""}${kb ? ` · ${kb} KB` : ""}`;
  }

  /* ---------------- Memory Star Graph (Astro-Cat Starlight Canvas) ---------------- */
  const CAT_COLORS = {
    fact: "#46DCFF",
    preference: "#FF94AA",
    plan: "#E4BE74",
    person: "#9D9BFF",
    note: "#3AD3A4",
  };
  async function loadMemory() {
    const q = $("in-mem-search").value.trim();
    S.memData = await apiGet(`/api/memory?q=${encodeURIComponent(q)}`);
    drawStarGraph();
    renderReminders(S.memData.reminders || []);
  }

  function drawStarGraph() {
    const cvs = $("star-canvas");
    if (!cvs) return;
    const rect = cvs.parentElement.getBoundingClientRect();
    if (rect.width < 10) return;
    const dpr = window.devicePixelRatio || 1;
    cvs.width = Math.floor(rect.width * dpr);
    cvs.height = Math.floor(rect.height * dpr);
    const ctx = cvs.getContext("2d");
    ctx.scale(dpr, dpr);
    const W = rect.width, H = rect.height;
    ctx.clearRect(0, 0, W, H);

    // 细腻星空背景微粒（确定性伪随机，稳定不闪烁）
    for (let i = 0; i < 42; i++) {
      const sx = ((i * 197 + 31) % 997) / 997 * W;
      const sy = ((i * 353 + 73) % 991) / 991 * H;
      const sr = (i % 3 === 0) ? 1.4 : 0.9;
      ctx.fillStyle = i % 5 === 0 ? "rgba(228, 190, 116, 0.36)" : "rgba(130, 215, 255, 0.25)";
      ctx.beginPath();
      ctx.arc(sx, sy, sr, 0, Math.PI * 2);
      ctx.fill();
    }

    const nodes = S.memData.nodes || [];
    const edges = S.memData.edges || [];
    if (!nodes.length) {
      ctx.fillStyle = "#8DA5CB";
      ctx.font = "13px 'Microsoft YaHei UI', sans-serif";
      ctx.textAlign = "center";
      ctx.fillText("星图还是空的 — 对 Lumo 说“记住我喜欢喝冰美式”或在下方添加一条记忆", W / 2, H / 2);
      S.starPositions = [];
      return;
    }

    // 黄金螺旋布局，稳定美观不乱跳
    const posMap = {};
    const cx = W / 2, cy = H / 2;
    const rx = Math.max(80, W * 0.40), ry = Math.max(70, H * 0.38);
    S.starPositions = nodes.map((n, i) => {
      const a = i * 2.39996;
      const r = Math.sqrt((i + 0.6) / (nodes.length + 0.4));
      const x = cx + Math.cos(a) * rx * r;
      const y = cy + Math.sin(a) * ry * r;
      const p = { ...n, x, y, rad: Math.min(13, 6.5 + (n.recall_count || 0) * 1.2) };
      posMap[n.id] = p;
      return p;
    });

    // Draw constellation edges
    ctx.lineWidth = 1.1;
    edges.forEach((e) => {
      const a = posMap[e.src], b = posMap[e.dst];
      if (!a || !b) return;
      ctx.strokeStyle = `rgba(94, 224, 255, ${Math.min(0.45, 0.14 + (e.weight || 0.2) * 0.3)})`;
      ctx.beginPath();
      ctx.moveTo(a.x, a.y);
      ctx.lineTo(b.x, b.y);
      ctx.stroke();
    });

    // Draw glowing stars
    S.starPositions.forEach((p) => {
      const col = CAT_COLORS[p.category] || "#46DCFF";
      const isSel = p.id === S.selectedMemId;

      // Soft ambient halo
      const grd = ctx.createRadialGradient(p.x, p.y, 1, p.x, p.y, p.rad + 10);
      grd.addColorStop(0, col + "55");
      grd.addColorStop(1, "rgba(0,0,0,0)");
      ctx.fillStyle = grd;
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.rad + 10, 0, Math.PI * 2);
      ctx.fill();

      if (isSel) {
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.rad + 6.5, 0, Math.PI * 2);
        ctx.strokeStyle = "#E4BE74";
        ctx.lineWidth = 2;
        ctx.stroke();
      }
      ctx.beginPath();
      ctx.arc(p.x, p.y, p.rad, 0, Math.PI * 2);
      ctx.fillStyle = col;
      ctx.fill();

      ctx.fillStyle = "#E6F1FF";
      ctx.font = "11px 'Microsoft YaHei UI', sans-serif";
      ctx.textAlign = "center";
      const lbl = p.content.length > 10 ? p.content.slice(0, 10) + "…" : p.content;
      ctx.fillText(lbl, p.x, p.y + p.rad + 15);
    });
  }

  function renderReminders(rems) {
    const list = $("rem-list");
    if (!rems.length) {
      list.innerHTML = `<div class="chat-empty">暂无提醒 — 说“10分钟后提醒我喝水”或直接点击「10 秒测试」</div>`;
      return;
    }
    const repMap = { once: "单次", daily: "每天", weekly: "每周" };
    const stMap = { pending: "待触发", fired: "已播报", done: "完成", cancelled: "已取消" };
    list.innerHTML = rems.map((r) => `
      <div class="rem-item">
        <div>
          <div class="rem-due">${esc(r.due_str)} · ${esc(repMap[r.repeat_rule] || r.repeat_rule)} · ${esc(stMap[r.status] || r.status)}</div>
          <div class="rem-text">${esc(r.content)}</div>
        </div>
        <button class="btn btn-ghost btn-sm" data-del-rem="${r.id}">删除</button>
      </div>`).join("");
    list.querySelectorAll("button[data-del-rem]").forEach((b) => {
      b.onclick = async () => {
        await apiPost("/api/reminder/delete", { id: Number(b.dataset.delRem) });
        loadMemory();
      };
    });
  }

  /* ---------------- Ambient Screen Observer Renderer ---------------- */
  function renderAmbient(amb) {
    if (!amb) return;
    const stats = amb.stats || {};
    const props = amb.proposals || [];
    const acts = amb.activities || [];

    $("amb-prop-cnt").textContent = props.length;
    const badge = $("nav-ambient-badge");
    if (badge) {
      badge.textContent = props.length;
      badge.style.display = props.length > 0 ? "inline-flex" : "none";
    }

    $("amb-stats-sub").textContent =
      `已巡检 ${stats.scans_checked || 0} 次 · 省流跳过 ${stats.skipped_unchanged || 0} 次 · LLM 抽取 ${stats.llm_calls || 0} 次 · 自动记入 ${stats.memories_saved || 0} 条星图记忆`;
    if ($("amb-model-pill") && stats.active_model) {
      $("amb-model-pill").textContent = stats.active_model;
      $("amb-model-pill").className = stats.active_model.startsWith("独立解耦") ? "pill ok" : "pill";
    }
    $("amb-status-bar").textContent =
      `状态：${stats.last_status || "待机"}` + (stats.last_window && stats.last_window !== "-" ? ` · 最近窗口：${stats.last_window}` : "") + ((stats.queue_pending || 0) > 0 ? ` · 队列待消化 ${stats.queue_pending} 帧` : "");

    const propEl = $("amb-prop-list");
    if (!props.length) {
      propEl.innerHTML = `<div class="chat-empty">暂无待确认日程 — 开启「环境读屏」或点击右上角立即分析授权窗口</div>`;
    } else {
      propEl.innerHTML = props.map((p) => {
        const isRes = p.action === "reschedule";
        const tag = isRes
          ? `<span class="pill warn">改期：${esc(p.old_due_str)} → ${esc(p.due_str)}</span>`
          : `<span class="pill ok">${esc(p.due_str)}</span>`;
        return `
          <div class="prop-card">
            <div style="min-width:0;flex:1">
              <div class="row-gap">${tag}<span class="pill">${esc(p.source_app)}</span></div>
              <div class="rem-text" style="margin-top:4px;font-weight:600">${esc(p.content)}</div>
              <div class="prop-meta">${esc(p.source_title || "")} · 置信度 ${Math.round((p.confidence || 0.8) * 100)}%</div>
            </div>
            <div class="row-gap" style="flex-shrink:0">
              <button class="btn btn-primary btn-sm" data-amb-ok="${esc(p.id)}">${isRes ? "确认改期" : "加入提醒"}</button>
              <button class="btn btn-ghost btn-sm" data-amb-no="${esc(p.id)}">忽略</button>
            </div>
          </div>`;
      }).join("");
      propEl.querySelectorAll("button[data-amb-ok]").forEach((b) => {
        b.onclick = async () => {
          const r = await apiPost("/api/ambient/approve", { id: b.dataset.ambOk });
          if (r.ok) { showToast("日程已生效", r.message); loadMemory(); }
        };
      });
      propEl.querySelectorAll("button[data-amb-no]").forEach((b) => {
        b.onclick = async () => { await apiPost("/api/ambient/dismiss", { id: b.dataset.ambNo }); };
      });
    }

    const actEl = $("amb-act-list");
    if (!acts.length) {
      actEl.innerHTML = `<div class="chat-empty">尚未产生自动感知记录（密码框/网银/无痕窗口永久硬跳过）</div>`;
    } else {
      actEl.innerHTML = acts.map((a) => `
        <div class="act-item">
          <div class="act-head"><span>${esc(a.app)} · ${esc(a.title || "")}</span><span class="num">${esc(a.time)}</span></div>
          <div>${esc(a.detail)}</div>
        </div>`).join("");
    }
  }

  /* ---------------- Screen & PC Tab ---------------- */
  async function loadWindows() {
    const res = await apiGet("/api/screen/windows");
    const tbody = $("win-tbody");
    const wins = res.windows || [];
    tbody.innerHTML = wins.map((w) => {
      const pill = w.allowed
        ? `<span class="pill ok">${w.allow_all ? "完全放行" : "白名单"}</span>`
        : `<span class="pill bad">${esc((w.deny_reason || "拦截").slice(0, 14))}</span>`;
      return `
        <tr>
          <td class="num">${esc(w.process)}</td>
          <td>${w.foreground ? "★ " : ""}${esc(w.title)}</td>
          <td>${pill}</td>
          <td style="text-align:right;white-space:nowrap">
            <button class="btn btn-ghost btn-sm" data-read="${esc(w.process)}">试读</button>
            <button class="btn btn-ghost btn-sm" data-addwl="${esc(w.process)}">+白</button>
          </td>
        </tr>`;
    }).join("");

    tbody.querySelectorAll("button[data-read]").forEach((b) => {
      b.onclick = async () => {
        $("read-out").textContent = "正在读取授权窗口文本…";
        const r = await apiPost("/api/screen/test_read", { hint: b.dataset.read });
        $("read-out").textContent = r.ok ? `[${r.mode} · ${r.elapsed_ms}ms]\n${r.summary}` : `拦截：${r.error}`;
      };
    });
    tbody.querySelectorAll("button[data-addwl]").forEach((b) => {
      b.onclick = async () => {
        const proc = b.dataset.addwl.toLowerCase();
        const cur = $("in-wl").value.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
        if (proc && proc !== "-" && !cur.includes(proc)) {
          cur.push(proc);
          $("in-wl").value = cur.sort().join(", ");
          await apiPost("/api/settings", { screen_whitelist: cur });
          showToast("白名单已更新", `已添加 ${proc}`);
          loadWindows();
        }
      };
    });
  }

  async function probeGpu() {
    $("accel-status").textContent = "正在检测本机 GPU / LM Studio / Ollama 状态…";
    const info = await apiGet("/api/gpu/status");
    const vmodels = info.ollama_vision_models?.length ? info.ollama_vision_models : (info.ollama_models || []);
    if (vmodels.length) {
      $("dl-local-vlm").innerHTML = vmodels.map((m) => `<option value="${esc(m)}"></option>`).join("");
    }
    const backend = info.local_backend || "LM Studio / Ollama";
    const olTxt = info.ollama_vision_models?.length
      ? `${backend} 视觉就绪: ${info.ollama_vision_models.slice(0, 2).join(", ")}`
      : (info.ollama_online ? `${backend} 在线 (${(info.ollama_models || [])[0] || "已就绪"})` : "LM Studio / Ollama 未启动(走云端)");
    $("accel-status").textContent = `OCR: ${info.ocr_hint || "-"}  |  ${olTxt}`;

    const btn = $("btn-install-cuda");
    if (info.has_ort_cuda) {
      btn.style.display = "none";
    } else if (info.has_nvidia_hw) {
      btn.style.display = "inline-flex";
      btn.textContent = "一键装 CUDA OCR";
      btn.disabled = false;
    } else {
      btn.style.display = "none";
    }
  }

  function showConfirmModal(info) {
    S.pendingConfirmId = info.id;
    $("cfm-title").textContent = `安全确认 — ${info.risk_level}`;
    $("cfm-badge").textContent = info.risk_level === "L3" ? "L3 高风险强制人工确认" : "L2 中风险操作确认";
    $("cfm-summary").textContent = info.summary || "-";
    openModal("modal-confirm");
  }

  function updateVpModal(ev) {
    if (!ev.active) { closeModal("modal-vp"); return; }
    openModal("modal-vp");
    const col = ev.collected ?? 0;
    const tgt = Math.max(1, ev.target ?? 3);
    const titleEl = $("vp-modal-title");
    if (titleEl) {
      titleEl.textContent = tgt === 1 ? "追加主人声纹（再说 1 句）" : `主人声纹录入向导（共 ${tgt} 句）`;
    }
    $("vp-ring-num").textContent = `${col} / ${tgt}`;
    $("vp-ring").classList.toggle("pulse", ev.stage === "recording" || ev.stage === "analyzing");
    $("vp-prompt").textContent = ev.message || (
      ev.stage === "done"
        ? "主人声纹录入完成！"
        : (tgt === 1 ? "请对着机器人自然说出 1 句话，录完后会自动追加保存…" : `请对着机器人说出第 ${Math.min(col + 1, tgt)} 句话…`)
    );
    const stepsWrap = $("vp-steps");
    if (stepsWrap) {
      stepsWrap.innerHTML = Array.from({ length: tgt }, (_, idx) => {
        const cls = "vp-step" + (idx < col ? " done" : (idx === col ? " active" : ""));
        return (idx > 0 ? '<div class="vp-line"></div>' : "") + `<div class="${cls}">${idx + 1}</div>`;
      }).join("");
    }
    if (ev.stage === "done") {
      showToast("声纹录入完成", "Lumo 现在已经记住主人的声音啦！");
      setTimeout(() => { closeModal("modal-vp"); refreshState(); }, 1300);
    }
  }

  /* ---------------- SSE Realtime Stream ---------------- */
  function connectSSE() {
    const es = new EventSource("/api/events");
    es.addEventListener("log", (e) => {
      const d = JSON.parse(e.data);
      if (d.line) appendLogLine(d.line);
    });
    es.addEventListener("chat", (e) => appendChatBubble(JSON.parse(e.data)));
    es.addEventListener("devices", (e) => renderDevices(JSON.parse(e.data)));
    es.addEventListener("monitors", (e) => renderMonitors(JSON.parse(e.data)));
    es.addEventListener("presence", (e) => {
      const d = JSON.parse(e.data);
      $("presence-pill").textContent = d.text || "";
      $("top-gaze").textContent = `${d.look ?? 0}%`;
      const curAtt = $("att-strip").textContent || "";
      if (curAtt.startsWith("实时感知") || curAtt.startsWith("实时注视")) {
        $("att-strip").textContent = `实时注视: ${d.look ?? 0}% (峰值 ${d.look_pk ?? d.look ?? 0}%) · 在座感知正常`;
      }
      if (d.state === "dim" || d.state === "off") {
        updateVisorMood("sleepy", d.state === "off" ? "护眼息屏休眠中" : "离座轻度调暗");
      } else if ((d.look ?? 0) >= 60) {
        updateVisorMood("focused", `正眼看着你 · ${d.look}%`);
      } else {
        updateVisorMood("happy", "在座陪伴中");
      }
    });
    es.addEventListener("ai_status", (e) => {
      const d = JSON.parse(e.data);
      $("ai-gw-sub").textContent = d.text || "";
      $("top-ai-state").textContent = d.connected ? "已就绪" : "待机";
    });
    es.addEventListener("attention", (e) => {
      const d = JSON.parse(e.data);
      $("top-gaze").textContent = `${d.look_now ?? 0}%`;
      $("att-strip").textContent = `实时注视: ${d.look_now ?? 0}% (峰值 ${d.look_peak ?? 0}%) · ${d.reason || "待机"}`;
    });
    es.addEventListener("snapshot", (e) => {
      const d = JSON.parse(e.data);
      renderSnapshot(d.b64, d.ts, d.kb);
    });
    es.addEventListener("vp_event", (e) => updateVpModal(JSON.parse(e.data)));
    es.addEventListener("memory_changed", () => { if (S.activeTab === "memory") loadMemory(); });
    es.addEventListener("ambient_update", (e) => renderAmbient(JSON.parse(e.data)));
    es.addEventListener("confirm_request", (e) => showConfirmModal(JSON.parse(e.data)));
    es.addEventListener("confirm_cleared", () => closeModal("modal-confirm"));
    es.addEventListener("toast", (e) => { const d = JSON.parse(e.data); showToast(d.title || "Lumo", d.message || ""); });
    es.addEventListener("cuda_install", (e) => {
      const d = JSON.parse(e.data);
      $("accel-status").textContent = d.status || "";
      if (!d.running) probeGpu();
    });
    es.addEventListener("cam_state", (e) => {
      const d = JSON.parse(e.data);
      S.camActive = !!d.running;
      $("btn-cam-toggle").textContent = S.camActive ? "停止实时画面" : "开启实时画面";
      if (!S.camActive) {
        $("cam-fps-pill").textContent = "IDLE · 0 FPS";
        $("cam-placeholder").textContent = "点击右上角「开启实时画面」建立局域网预览流";
        if ($("cam-img").style.display !== "block") $("cam-placeholder").style.display = "block";
      } else if (d.status) {
        $("cam-fps-pill").textContent = d.yielding ? "避让中" : "连接中…";
        if ($("cam-img").style.display !== "block") {
          $("cam-placeholder").textContent = d.status;
          $("cam-placeholder").style.display = "block";
        }
      }
    });
    es.addEventListener("cam_frame", (e) => {
      if (!S.camActive) return;
      const d = JSON.parse(e.data);
      $("cam-fps-pill").textContent = `LIVE · ${d.fps} FPS · ${d.kb} KB`;
      if (S.camImgBusy) return;
      const img = $("cam-img");
      S.camImgBusy = true;
      const done = () => { S.camImgBusy = false; };
      img.onload = () => {
        done();
        img.style.display = "block";
        $("cam-placeholder").style.display = "none";
      };
      img.onerror = done;
      img.src = `/api/camera/frame?t=${Date.now()}`;
    });
    es.addEventListener("state_dirty", () => refreshState());
  }

  async function refreshState() {
    const st = await apiGet("/api/state");
    applyStateToUI(st);
  }

  /* ---------------- Event Bindings ---------------- */
  function bindEvents() {
    document.querySelectorAll(".nav-item").forEach((b) => { b.onclick = () => switchTab(b.dataset.tab); });
    document.querySelectorAll("[data-close]").forEach((b) => { b.onclick = () => closeModal(b.dataset.close); });

    $("btn-hide-tray").onclick = () => apiPost("/api/window/hide");

    // Log drawer
    $("btn-toggle-log").onclick = () => $("log-drawer").classList.toggle("collapsed");
    $("btn-log-close").onclick = () => $("log-drawer").classList.add("collapsed");
    $("btn-log-bottom").onclick = () => {
      $("chk-log-follow").checked = true;
      $("log-body").scrollTop = $("log-body").scrollHeight;
    };
    $("btn-log-clear").onclick = async () => {
      await apiPost("/api/logs/clear");
      $("log-body").textContent = "";
      S.logCount = 0;
      $("log-count").textContent = "0";
    };

    // Devices & Display
    $("seg-conn-mode").querySelectorAll("button").forEach((b) => {
      b.onclick = async () => {
        setSeg("seg-conn-mode", b.dataset.val);
        await apiPost("/api/settings", { conn_mode: b.dataset.val });
      };
    });
    $("btn-ble-scan").onclick = async () => { await apiPost("/api/device/ble_scan"); showToast("蓝牙扫描", "正在搜索附近的 DeskBot / Lumo 设备…"); };
    $("btn-add-dev").onclick = () => openModal("modal-add-dev");
    $("btn-add-dev-ok").onclick = async () => {
      const r = await apiPost("/api/device/add", { ip: $("in-add-ip").value, name: $("in-add-name").value });
      if (r.ok) { closeModal("modal-add-dev"); showToast("已添加设备", "正在建立连接…"); }
      else showToast("添加失败", r.error || "请输入有效 IP");
    };
    $("btn-push-wifi").onclick = async () => {
      const r = await apiPost("/api/device/push_wifi", {
        id: S.selectedDevId,
        ssid: $("in-wifi-ssid").value,
        password: $("in-wifi-pass").value,
      });
      showToast(r.ok ? "正在配网" : "配网提示", r.ok ? "已通过蓝牙保底通道下发 Wi-Fi 凭证" : r.error);
    };
    $("btn-mode-wifi").onclick = () => apiPost("/api/device/mode", { id: S.selectedDevId, usb: 0 });
    $("btn-mode-usb").onclick = () => apiPost("/api/device/mode", { id: S.selectedDevId, usb: 1 });
    $("btn-calibrate-bg").onclick = async () => {
      const r = await apiPost("/api/device/calibrate_bg", { id: S.selectedDevId });
      showToast("空座标定", r.ok ? "请离开座位 5 秒，小板将自动采集空座背景" : r.error);
    };

    $("btn-mon-refresh").onclick = () => apiPost("/api/display", { action: "refresh" });
    document.querySelectorAll("button[data-disp]").forEach((b) => {
      b.onclick = () => apiPost("/api/display", { action: b.dataset.disp });
    });
    $("chk-autostart").onchange = () => apiPost("/api/settings", { autostart: $("chk-autostart").checked });
    $("chk-paused").onchange = () => apiPost("/api/settings", { paused: $("chk-paused").checked });
    $("chk-guard-input").onchange = () => apiPost("/api/settings", { guard_input: $("chk-guard-input").checked });
    $("sel-off-mode").onchange = () => apiPost("/api/settings", { off_mode: $("sel-off-mode").value });
    $("btn-save-disp").onclick = async () => {
      await apiPost("/api/settings", {
        dim_sec: Number($("in-dim-sec").value || 30),
        off_sec: Number($("in-off-sec").value || 120),
        min_bright: Number($("in-min-bright").value || 0),
        off_mode: $("sel-off-mode").value,
      });
      showToast("控屏阈值已保存", "已同步到在线设备");
    };

    // AI Voice & TTS
    $("chk-ai-enabled").onchange = () => apiPost("/api/settings", { ai_enabled: $("chk-ai-enabled").checked });
    $("chk-ai-no-think").onchange = async () => {
      const on = $("chk-ai-no-think").checked;
      await apiPost("/api/settings", { ai_disable_thinking: on });
      showToast(on ? "已关闭深度思考" : "已开启深度思考", on ? "后续请求自动关闭 qwen3 / DeepSeek / GLM / 豆包的思考链，响应更快" : "模型将先深度思考再回答，响应会明显变慢");
    };
    $("seg-dialog-mode").querySelectorAll("button").forEach((b) => {
      b.onclick = async () => {
        setSeg("seg-dialog-mode", b.dataset.val);
        await apiPost("/api/settings", { dialog_mode: b.dataset.val });
      };
    });
    ["chk-vp-strict", "chk-gaze-boost", "chk-allow-clarify", "in-vp-th"].forEach((id) => {
      $(id).onchange = () => apiPost("/api/settings", {
        vp_strict_owner: $("chk-vp-strict").checked,
        gaze_boost: $("chk-gaze-boost").checked,
        allow_clarify: $("chk-allow-clarify").checked,
        vp_threshold: Number($("in-vp-th").value || 0.48),
      });
    });

    $("btn-vp-enroll").onclick = () => apiPost("/api/vp/start", { target: 3, append: false });
    $("btn-vp-append").onclick = () => apiPost("/api/vp/start", { target: 1, append: true });
    $("btn-vp-clear").onclick = async () => {
      if (confirm("确认清空已录入的主人声纹？")) { await apiPost("/api/vp/clear"); showToast("已清空", "主人声纹已重置"); }
    };
    $("btn-vp-cancel").onclick = $("btn-vp-close").onclick = () => apiPost("/api/vp/cancel");

    $("sel-ai-preset").onchange = () => syncAiPresetModels($("sel-ai-preset").value, true);

    // 模型下拉选择器：点击箭头始终展开全部模型（不会被当前值过滤成只剩 1 项），打字时实时筛选
    $("btn-ai-model-drop").onclick = (e) => {
      e.preventDefault();
      e.stopPropagation();
      const menu = $("ai-model-menu");
      if (menu.classList.contains("open")) closeModelDropMenu();
      else openModelDropMenu("");
    };
    $("in-ai-model").onfocus = () => openModelDropMenu("");
    $("in-ai-model").oninput = () => openModelDropMenu($("in-ai-model").value);
    $("in-ai-model").onkeydown = (e) => { if (e.key === "Escape" || e.key === "Enter") closeModelDropMenu(); };
    document.addEventListener("click", (e) => {
      const combo = $("ai-model-combo");
      if (combo && !combo.contains(e.target)) closeModelDropMenu();
    });

    // 填完 / 粘贴 API Key 后自动防抖拉取模型列表 + 手动拉取 & 测试连接按钮
    let _keyFetchTimer = null;
    const scheduleAutoFetchModels = (delayMs = 750) => {
      clearTimeout(_keyFetchTimer);
      const val = $("in-ai-key").value.trim();
      if (val.length < 8) return;
      _keyFetchTimer = setTimeout(() => fetchAiModels(false), delayMs);
    };
    $("in-ai-key").addEventListener("input", () => scheduleAutoFetchModels(750));
    $("in-ai-key").addEventListener("paste", () => scheduleAutoFetchModels(220));
    $("in-ai-key").addEventListener("blur", () => {
      clearTimeout(_keyFetchTimer);
      if ($("in-ai-key").value.trim().length >= 8) fetchAiModels(false);
    });
    $("btn-fetch-models").onclick = () => fetchAiModels(true);
    $("btn-test-ai").onclick = () => testAiConnection();
    $("sel-tts-provider").onchange = () => {
      const pid = $("sel-tts-provider").value;
      syncTtsVoices(pid);
      const savedKeys = S.state?.cfg?.tts_provider_keys || {};
      if (savedKeys[pid]) $("in-tts-key").value = savedKeys[pid];
      const p = (S.meta?.tts_providers || []).find((x) => x.id === pid);
      if (p?.defaults) {
        $("in-adv-tts-url").value = p.defaults.base_url || "";
        $("in-adv-tts-model").value = p.defaults.model || "";
      }
    };
    $("btn-open-adv").onclick = () => openModal("modal-adv");
    const saveAiAll = async () => {
      await apiPost("/api/settings", {
        ai_preset: $("sel-ai-preset").value,
        ai_model: $("in-ai-model").value.trim(),
        ai_api_key: $("in-ai-key").value.trim(),
        ai_base_url: $("in-adv-ai-url").value.trim(),
        wake_words: $("in-wake-words").value.trim(),
        tts_provider: $("sel-tts-provider").value,
        tts_voice: $("sel-tts-voice").value,
        tts_api_key: $("in-tts-key").value.trim(),
        tts_base_url: $("in-adv-tts-url").value.trim(),
        tts_model: $("in-adv-tts-model").value.trim(),
        tts_volume: Number($("in-adv-tts-vol").value || 0.85),
        asr_model: $("sel-asr-model").value,
      });
      closeModal("modal-adv");
      showToast("AI 配置已保存", `${$("in-ai-model").value} · 配置实时生效`);
    };
    $("btn-save-ai").onclick = saveAiAll;
    $("btn-adv-save").onclick = saveAiAll;
    $("btn-test-tts").onclick = async () => { await saveAiAll(); await apiPost("/api/ai/test_tts"); };
    $("btn-clear-chat").onclick = async () => {
      await apiPost("/api/ai/clear_history");
      $("chat-feed").innerHTML = `<div class="chat-empty">上下文记忆已清空</div>`;
    };
    $("btn-snap-now").onclick = () => apiPost("/api/ai/snapshot");
    const sendManual = async (withPhoto) => {
      const txt = $("in-chat-ask").value.trim();
      if (!txt) return;
      $("in-chat-ask").value = "";
      await apiPost("/api/ai/ask", { text: txt, with_photo: withPhoto });
    };
    $("btn-chat-ask").onclick = () => sendManual(false);
    $("btn-chat-ask-photo").onclick = () => sendManual(true);
    $("in-chat-ask").onkeydown = (e) => { if (e.key === "Enter") sendManual(false); };

    // Camera
    $("btn-cam-toggle").onclick = async () => {
      const btn = $("btn-cam-toggle");
      if (btn.disabled) return;
      btn.disabled = true;
      const next = !S.camActive;
      try {
        const res = await apiPost("/api/camera/stream", { enabled: next });
        S.camActive = !!res.running;
        btn.textContent = S.camActive ? "停止实时画面" : "开启实时画面";
        if (S.camActive) {
          $("cam-fps-pill").textContent = "连接中…";
          if ($("cam-img").style.display !== "block") {
            $("cam-placeholder").textContent = res.status || "正在连接机器人镜头画面…";
          }
        } else {
          $("cam-fps-pill").textContent = "IDLE · 0 FPS";
        }
      } catch (err) {
        showToast("实时画面切换失败", String(err || "请重试"));
      } finally {
        btn.disabled = false;
      }
    };

    // Memory Star Graph
    $("btn-mem-refresh").onclick = loadMemory;
    $("in-mem-search").oninput = loadMemory;
    $("btn-mem-add").onclick = async () => {
      const c = $("in-mem-add").value.trim();
      if (!c) return;
      await apiPost("/api/memory/add", { content: c, category: $("sel-mem-cat").value });
      $("in-mem-add").value = "";
      loadMemory();
    };
    $("star-canvas").onclick = (e) => {
      const rect = $("star-canvas").getBoundingClientRect();
      const mx = e.clientX - rect.left, my = e.clientY - rect.top;
      let hit = null, best = 24;
      S.starPositions.forEach((p) => {
        const d = Math.hypot(p.x - mx, p.y - my);
        if (d < best) { best = d; hit = p; }
      });
      S.selectedMemId = hit ? hit.id : null;
      drawStarGraph();
      if (hit) {
        $("star-detail-txt").textContent = `#${hit.id} · ${hit.content}  (召回 ${hit.recall_count} 次)`;
        $("btn-del-mem").style.display = "inline-flex";
      } else {
        $("star-detail-txt").textContent = "点击任意星点查看完整记忆内容与关联标签";
        $("btn-del-mem").style.display = "none";
      }
    };
    $("btn-del-mem").onclick = async () => {
      if (!S.selectedMemId) return;
      await apiPost("/api/memory/delete", { id: S.selectedMemId });
      S.selectedMemId = null;
      $("btn-del-mem").style.display = "none";
      loadMemory();
    };
    $("btn-rem-add").onclick = async () => {
      const r = await apiPost("/api/reminder/add", { text: $("in-rem-nl").value });
      if (r.ok) { $("in-rem-nl").value = ""; loadMemory(); showToast("提醒已添加", r.content); }
      else showToast("未识别到时间", r.error);
    };
    $("btn-rem-test").onclick = async () => { await apiPost("/api/reminder/test"); loadMemory(); showToast("测试提醒", "10 秒后自动播报"); };

    // PC & Screen Guard
    const savePcPolicy = async () => {
      const allowAll = $("seg-screen-mode").querySelector("button.active")?.dataset.val === "allow_all";
      const localEng = $("sel-local-engine") ? $("sel-local-engine").value : "auto";
      if ($("in-local-url")) {
        $("in-local-url").style.display = localEng === "custom" ? "" : "none";
      }
      await apiPost("/api/settings", {
        screen_read_enabled: $("chk-screen-read").checked,
        screen_allow_all: allowAll,
        computer_use_enabled: $("chk-pc-use").checked,
        computer_l2_auto: $("chk-l2-auto").checked,
        computer_prewarm_ocr: $("chk-prewarm").checked,
        computer_gpu_ocr: $("chk-gpu-ocr").checked,
        computer_local_vlm_enabled: $("chk-local-vlm").checked,
        computer_local_engine: localEng,
        computer_local_vlm_url: $("in-local-url") ? $("in-local-url").value.trim() : "",
        computer_local_vlm_model: $("in-local-vlm").value.trim(),
        computer_visual_max_steps: Number($("in-max-steps").value || 12),
      });
      loadWindows();
    };
    $("seg-screen-mode").querySelectorAll("button").forEach((b) => {
      b.onclick = () => { setSeg("seg-screen-mode", b.dataset.val); savePcPolicy(); };
    });
    ["chk-screen-read", "chk-pc-use", "chk-l2-auto", "chk-prewarm", "chk-gpu-ocr", "chk-local-vlm", "sel-local-engine", "in-local-url", "in-local-vlm", "in-max-steps"].forEach((id) => {
      if ($(id)) {
        $(id).onchange = async () => {
          await savePcPolicy();
          if (id === "sel-local-engine" || id === "in-local-url") probeGpu();
        };
      }
    });

    // Ambient Screen Observer Controls
    const saveAmbientPolicy = async (showNotice = false) => {
      const remMode = $("seg-amb-rem-mode").querySelector("button.active")?.dataset.val || "confirm";
      const visMode = $("seg-amb-vision-mode")?.querySelector("button.active")?.dataset.val || "ocr_text";
      await apiPost("/api/settings", {
        ambient_observe_enabled: $("chk-amb-enabled").checked,
        ambient_auto_memory: $("chk-amb-auto-mem").checked,
        ambient_voice_nudge: $("chk-amb-voice").checked,
        ambient_interval_sec: Number($("in-amb-interval").value || 5),
        ambient_reminder_mode: remMode,
        ambient_vision_mode: visMode,
        ambient_ai_preset: $("sel-amb-preset").value,
        ambient_ai_model: $("in-amb-model").value.trim(),
        ambient_ai_api_key: $("in-amb-key").value.trim(),
      });
      if (showNotice) {
        const preset = $("sel-amb-preset").value;
        const key = $("in-amb-key").value.trim();
        const isOl = preset.toLowerCase().includes("ollama");
        showToast("后台分析模型已保存", (preset && (isOl || key)) ? `已解耦独立运行 (${$("in-amb-model").value.trim() || "默认轻量模型"})` : "已回退跟随主聊天模型");
      }
    };
    $("seg-amb-rem-mode").querySelectorAll("button").forEach((b) => {
      b.onclick = () => { setSeg("seg-amb-rem-mode", b.dataset.val); saveAmbientPolicy(false); };
    });
    $("seg-amb-vision-mode")?.querySelectorAll("button").forEach((b) => {
      b.onclick = () => {
        setSeg("seg-amb-vision-mode", b.dataset.val);
        saveAmbientPolicy(false);
        showToast("分析引擎已切换", b.dataset.val === "vision_vlm" ? "多模态整窗识图（分清左右气泡、群名与上下文）" : "本地 OCR 传字（极省流量）");
      };
    });
    ["chk-amb-enabled", "chk-amb-auto-mem", "chk-amb-voice", "in-amb-interval"].forEach((id) => {
      $(id).onchange = () => saveAmbientPolicy(false);
    });
    $("sel-amb-preset").onchange = () => {
      const v = $("sel-amb-preset").value;
      if (v.includes("智谱") && !$("in-amb-model").value.trim()) $("in-amb-model").value = "glm-4.6-flash";
      else if (v.toLowerCase().includes("ollama") && !$("in-amb-model").value.trim()) $("in-amb-model").value = "qwen2.5:3b";
      else if (!v) { $("in-amb-model").value = ""; $("in-amb-key").value = ""; }
      saveAmbientPolicy(false);
    };
    $("btn-save-amb-llm").onclick = () => saveAmbientPolicy(true);
    const triggerAmbientScan = async () => {
      showToast("环境读屏", "正在分析当前授权窗口中的文档/消息…");
      const r = await apiPost("/api/ambient/analyze_now", {});
      if (!r.ok) showToast("分析提示", r.error || "当前无授权窗口");
      else if (r.skipped || !r.worth) showToast("分析完成", r.summary || r.reason || "暂无需要记入星图的新内容");
      else {
        showToast(`✨ 已分析 ${r.app || "窗口"}`, r.summary || `记入 ${(r.memories || []).length} 条记忆 / ${(r.proposals || []).length} 条待确认日程`);
        if (S.activeTab === "memory") loadMemory();
      }
    };
    $("btn-amb-scan-now").onclick = triggerAmbientScan;
    $("btn-amb-scan-mem").onclick = triggerAmbientScan;
    $("btn-save-wl").onclick = async () => {
      const wl = $("in-wl").value.split(",").map((x) => x.trim().toLowerCase()).filter(Boolean);
      await apiPost("/api/settings", { screen_whitelist: wl });
      showToast("白名单已保存", `共 ${wl.length} 个进程`);
      loadWindows();
    };
    $("btn-win-refresh").onclick = loadWindows;
    $("btn-probe-gpu").onclick = probeGpu;
    $("btn-install-cuda").onclick = async () => {
      if (!confirm("将为你安装匹配 CUDA 12 的 onnxruntime-gpu 加速库（约 240MB），装完重启生效。立即开始？")) return;
      const r = await apiPost("/api/gpu/install_cuda");
      if (!r.ok) showToast("提示", r.error);
    };

    const runPcCmd = async (cmd) => {
      const out = $("pc-out");
      out.textContent += `[${new Date().toTimeString().slice(0, 8)}] ▶ ${cmd}\n`;
      out.scrollTop = out.scrollHeight;
      const r = await apiPost("/api/pc/run", { cmd });
      out.textContent += `  ${r.ok ? "✅" : (r.denied ? "🛑" : "❌")} [${r.track} · ${r.risk} · ${r.elapsed_ms}ms] ${r.message}\n`;
      out.scrollTop = out.scrollHeight;
      if (r.cache_count !== undefined) $("lbl-cache-cnt").textContent = r.cache_count;
    };
    $("btn-run-pc").onclick = () => runPcCmd($("in-pc-cmd").value.trim());
    $("in-pc-cmd").onkeydown = (e) => { if (e.key === "Enter") runPcCmd($("in-pc-cmd").value.trim()); };
    $("pc-quick-chips").querySelectorAll("button").forEach((b) => {
      b.onclick = () => { $("in-pc-cmd").value = b.dataset.cmd; runPcCmd(b.dataset.cmd); };
    });
    $("btn-scan-uia").onclick = async () => {
      const r = await apiPost("/api/pc/scan_uia");
      const lines = [`🌳 UIA 控件树 (${r.elapsed_ms}ms) — ${r.title}`].concat(
        (r.items || []).map((n) => `  #${n.idx} [${n.type}] ${n.name} @ (${n.center[0]},${n.center[1]})`)
      );
      $("pc-out").textContent += lines.join("\n") + "\n";
      $("pc-out").scrollTop = $("pc-out").scrollHeight;
    };
    $("btn-clear-cache").onclick = async () => {
      await apiPost("/api/pc/clear_cache");
      $("lbl-cache-cnt").textContent = "0";
      showToast("技能缓存", "已清空本地技能缓存");
    };

    // L2 / L3 Confirm Modal
    $("btn-cfm-allow").onclick = async () => {
      await apiPost("/api/pc/confirm", { id: S.pendingConfirmId, approved: true });
      closeModal("modal-confirm");
    };
    $("btn-cfm-deny").onclick = async () => {
      await apiPost("/api/pc/confirm", { id: S.pendingConfirmId, approved: false });
      closeModal("modal-confirm");
    };

    window.addEventListener("resize", () => { if (S.activeTab === "memory") drawStarGraph(); });
  }

  async function boot() {
    initTheme();
    bindEvents();
    S.meta = await apiGet("/api/meta");
    await refreshState();
    connectSSE();
  }

  boot();
})();

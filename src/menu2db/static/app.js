(() => {
  'use strict';

  /* =========================================================
   * Menu2DB 前端（无框架、无构建、离线可用）
   * 页面类型由 <body data-page="upload|review"> 区分。
   * 所有用户数据只用 textContent 写入，避免 XSS。
   * ========================================================= */

  const POLL_MS = 1500;

  const BATCH_STATUS = {
    draft: { label: '待识别', tone: 'pending' },
    recognizing: { label: '识别中', tone: 'running' },
    ready: { label: '待校对', tone: 'ready' },
    confirmed: { label: '已入库', tone: 'ok' },
  };

  const PAGE_STATUS = {
    pending: { label: '待识别', tone: 'pending' },
    running: { label: '识别中', tone: 'running' },
    ok: { label: '已识别', tone: 'ok' },
    failed: { label: '失败', tone: 'error' },
  };

  const PAGE_STATE_CLASS = {
    pending: 'state-pending',
    running: 'state-running',
    ok: 'state-ok',
    failed: 'state-failed',
  };

  const SOURCE_KIND = { images: '图片', pdf: 'PDF', mixed: '图片 + PDF' };

  const WARNING_LABELS = {
    name_missing: '名称缺失',
    price_missing: '价格缺失',
    price_unparsed: '价格无法解析',
    invalid_range: '区间异常',
    negative_price: '负价',
    low_confidence: '置信度低',
    model_price_mismatch: '模型不一致',
    price_conflict: '价格冲突',
    duplicate_possible: '疑似重复',
    unusual_price: '价格异常',
    zero_price: '零价',
    merged_cell: '合并单元格',
    shared_price: '共享价格',
    unreadable: '不可读',
    category_missing: '缺分类',
    unit_inferred: '单位推断',
    category_merged: '分类合并',
    colloquial_numeral: '口语数字',
    dual_read_conflict: '双读冲突',
    dual_read_single: '仅单路读到',
  };

  const WARNING_LEVELS = {
    name_missing: 'error',
    price_missing: 'error',
    price_unparsed: 'error',
    invalid_range: 'error',
    negative_price: 'error',
    low_confidence: 'warn',
    model_price_mismatch: 'warn',
    price_conflict: 'warn',
    duplicate_possible: 'warn',
    unusual_price: 'warn',
    zero_price: 'warn',
    merged_cell: 'warn',
    shared_price: 'warn',
    unreadable: 'warn',
    category_missing: 'warn',
    unit_inferred: 'info',
    category_merged: 'info',
    colloquial_numeral: 'info',
    dual_read_conflict: 'warn',
    dual_read_single: 'warn',
  };

  const KIND_OPTIONS = [
    ['fixed', '固定'],
    ['range', '区间'],
    ['from', '起价'],
    ['market', '时价'],
    ['free', '免费'],
    ['unknown', '未识别'],
  ];

  const KIND_LABELS = Object.fromEntries(KIND_OPTIONS);

  const DEFAULT_EXTRACTION_MODES = [
    { id: 'ocr_llm', label: '本地 OCR + 文本模型', requires_vision: false },
    { id: 'vlm', label: '视觉模型直读', requires_vision: true },
    { id: 'dual', label: '双读交叉校验', requires_vision: true },
  ];

  const MODE_LABELS = {
    ocr_llm: '本地 OCR + 文本模型',
    vlm: '视觉模型直读',
    dual: '双读交叉校验',
  };

  let pasteSeq = 0;
  let uidSeq = 0;

  /* --------------------------- 基础工具 --------------------------- */

  class ApiError extends Error {
    constructor(status, payload) {
      const info = (payload && payload.error) || (payload && payload.code ? payload : {}) || {};
      super(info.message || `请求失败（HTTP ${status || '网络错误'}）`);
      this.name = 'ApiError';
      this.status = status || 0;
      this.code = info.code || 'http_error';
      this.details = info.details === undefined ? null : info.details;
    }
  }

  function errorFromResponse(status, payload) {
    const raw = payload && payload.error ? payload.error : payload || {};
    return new ApiError(status, {
      error: {
        code: raw.code || 'http_error',
        message: raw.message || `请求失败（HTTP ${status}）`,
        details: raw.details === undefined ? null : raw.details,
      },
    });
  }

  async function api(path, options = {}) {
    const opts = { method: options.method || 'GET', headers: Object.assign({}, options.headers) };
    if (options.body !== undefined) {
      if (options.body instanceof FormData) {
        opts.body = options.body;
      } else {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(options.body);
      }
    }
    let res;
    try {
      res = await fetch(path, opts);
    } catch (err) {
      throw new ApiError(0, {
        error: {
          code: 'network_error',
          message: '无法连接本地服务，请确认 menu2db 正在运行。',
        },
      });
    }
    if (res.status === 204) return null;
    const type = res.headers.get('content-type') || '';
    if (!res.ok) {
      let payload = null;
      if (type.includes('json')) {
        try { payload = await res.json(); } catch (err) { payload = null; }
      }
      throw errorFromResponse(res.status, payload);
    }
    if (type.includes('json')) {
      try { return await res.json(); } catch (err) { return null; }
    }
    return res;
  }

  function byId(id) { return document.getElementById(id); }

  function make(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text != null) node.textContent = String(text);
    return node;
  }

  function clear(node) {
    if (!node) return;
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function clamp(value, min, max) {
    return Math.min(max, Math.max(min, value));
  }

  function pad2(n) { return String(n).padStart(2, '0'); }

  function formatBytes(bytes) {
    if (bytes == null || Number.isNaN(Number(bytes))) return '';
    let value = Number(bytes);
    if (value < 1024) return `${value} B`;
    const units = ['KB', 'MB', 'GB'];
    let idx = -1;
    do { value /= 1024; idx += 1; } while (value >= 1024 && idx < units.length - 1);
    return `${value >= 10 ? Math.round(value) : value.toFixed(1)} ${units[idx]}`;
  }

  function formatDate(value) {
    if (!value) return '—';
    const raw = String(value);
    // 后端统一存储朴素 UTC 时间；无时区后缀时补 Z 再转本地时间显示。
    const hasZone = /[zZ]$|[+-]\d{2}:?\d{2}$/.test(raw);
    const normalized = /^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}/.test(raw)
      ? raw.replace(' ', 'T') + (hasZone ? '' : 'Z')
      : raw;
    const date = new Date(normalized);
    if (Number.isNaN(date.getTime())) return raw;
    return `${date.getFullYear()}-${pad2(date.getMonth() + 1)}-${pad2(date.getDate())} ` +
      `${pad2(date.getHours())}:${pad2(date.getMinutes())}`;
  }

  function yuanText(cents) {
    if (cents == null || cents === '') return '';
    const value = Number(cents);
    if (!Number.isFinite(value)) return '';
    return (value / 100).toFixed(2);
  }

  function priceInfo(item) {
    const kind = item.price_kind || 'unknown';
    const min = item.price_min_cents;
    const max = item.price_max_cents;
    const currency = item.currency && item.currency !== 'CNY' ? `${item.currency} ` : '¥';
    if (kind === 'market') return { text: '时价', cls: 'kind-market' };
    if (kind === 'free') return { text: '免费', cls: 'kind-free' };
    if (kind === 'from') {
      return min != null
        ? { text: `${currency}${yuanText(min)} 起`, cls: '' }
        : { text: '起价待补', cls: 'kind-unknown' };
    }
    if (kind === 'range') {
      return min != null && max != null
        ? { text: `${currency}${yuanText(min)}–${yuanText(max)}`, cls: 'is-range' }
        : { text: '区间待补', cls: 'kind-unknown' };
    }
    if (kind === 'fixed') {
      return min != null
        ? { text: `${currency}${yuanText(min)}`, cls: '' }
        : { text: '价格待补', cls: 'kind-unknown' };
    }
    return { text: '未识别', cls: 'kind-unknown is-muted' };
  }

  function warningLevel(warning) {
    return warning.level || WARNING_LEVELS[warning.code] || 'info';
  }

  function warningLabel(warning) {
    return WARNING_LABELS[warning.code] || warning.code || '警告';
  }

  function warningRank(level) {
    return level === 'error' ? 0 : level === 'warn' ? 1 : 2;
  }

  function warningsOf(item) {
    return Array.isArray(item.warnings) ? item.warnings : [];
  }

  function itemHasError(item) {
    return warningsOf(item).some((w) => warningLevel(w) === 'error');
  }

  function itemHasWarn(item) {
    return warningsOf(item).some((w) => warningLevel(w) === 'warn');
  }

  function itemMaxLevel(item) {
    const levels = warningsOf(item).map(warningLevel);
    if (levels.includes('error')) return 'error';
    if (levels.includes('warn')) return 'warn';
    if (levels.includes('info')) return 'info';
    return '';
  }

  function isLowConfidence(item) {
    const confidence = Number(item.confidence);
    if (item.confidence != null && Number.isFinite(confidence) && confidence < 0.6) return true;
    return warningsOf(item).some((w) => w.code === 'low_confidence');
  }

  function confidenceLevel(confidence) {
    if (confidence == null || !Number.isFinite(Number(confidence))) return 'missing';
    const value = Number(confidence);
    if (value < 0.6) return 'error';
    if (value < 0.85) return 'warn';
    return 'ok';
  }

  function setBadge(el, label, tone) {
    if (!el) return;
    el.className = `badge badge-${tone || 'pending'}`;
    clear(el);
    el.append(make('span', 'dot'));
    el.append(document.createTextNode(label || '—'));
  }

  function fileKey(file) {
    return `${file.name}|${file.size}|${file.type}`;
  }

  /* --------------------------- 提示与弹窗 --------------------------- */

  function toast(message, tone = 'info', duration = 4500) {
    const region = byId('toast-region');
    if (!region) return;
    while (region.children.length >= 4) region.firstElementChild.remove();
    const node = make('div', `toast toast-${tone}`, message);
    region.append(node);
    window.setTimeout(() => node.remove(), duration);
  }

  const modalState = {
    root: null,
    title: null,
    body: null,
    error: null,
    ok: null,
    cancel: null,
    prevFocus: null,
    options: null,
    busy: false,
  };

  function setupModal() {
    const root = byId('modal');
    if (!root) return;
    modalState.root = root;
    modalState.title = byId('modal-title');
    modalState.body = byId('modal-body');
    modalState.error = byId('modal-error');
    modalState.ok = byId('modal-ok');
    modalState.cancel = byId('modal-cancel');

    modalState.cancel.addEventListener('click', () => {
      if (!modalState.busy) closeModal();
    });
    modalState.ok.addEventListener('click', runModalOk);
    root.addEventListener('mousedown', (event) => {
      if (event.target === root && !modalState.busy) closeModal();
    });
    document.addEventListener('keydown', (event) => {
      if (!modalState.root || modalState.root.hidden) return;
      if (event.key === 'Escape' && !modalState.busy) {
        event.preventDefault();
        closeModal();
        return;
      }
      if (event.key === 'Tab') trapModalFocus(event);
    });
  }

  function trapModalFocus(event) {
    const focusables = Array.from(
      modalState.root.querySelectorAll(
        'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => !el.disabled && !el.hidden && el.offsetParent !== null);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  function openModal(options) {
    if (!modalState.root) return;
    modalState.options = options || {};
    modalState.busy = false;
    modalState.prevFocus = document.activeElement;
    modalState.title.textContent = modalState.options.title || '请确认';
    clear(modalState.body);
    if (modalState.options.body && modalState.options.body.nodeType) {
      modalState.body.append(modalState.options.body);
    } else if (typeof modalState.options.body === 'string') {
      modalState.body.append(make('p', null, modalState.options.body));
    }
    modalState.error.hidden = true;
    modalState.error.textContent = '';
    modalState.ok.textContent = modalState.options.okText || '确定';
    modalState.ok.className = `btn ${modalState.options.tone === 'danger' ? 'btn-danger' : 'btn-primary'}`;
    modalState.ok.disabled = false;
    modalState.cancel.textContent = modalState.options.cancelText || '取消';
    modalState.cancel.disabled = false;
    modalState.cancel.hidden = Boolean(modalState.options.hideCancel);
    modalState.root.hidden = false;
    document.body.classList.add('modal-open');
    window.requestAnimationFrame(() => {
      const target = modalState.options && modalState.options.initialFocus;
      if (target && typeof target.focus === 'function') target.focus();
      else modalState.ok.focus();
    });
  }

  function closeModal() {
    if (!modalState.root) return;
    modalState.root.hidden = true;
    document.body.classList.remove('modal-open');
    if (modalState.body) clear(modalState.body);
    const previous = modalState.prevFocus;
    modalState.options = null;
    modalState.prevFocus = null;
    if (previous && typeof previous.focus === 'function' && previous.isConnected) {
      try { previous.focus(); } catch (err) { /* 元素已移除 */ }
    }
  }

  async function runModalOk() {
    if (!modalState.options || modalState.busy) return;
    const onOk = modalState.options.onOk;
    if (!onOk) {
      closeModal();
      return;
    }
    modalState.busy = true;
    const originalText = modalState.ok.textContent;
    modalState.ok.disabled = true;
    modalState.ok.textContent = '处理中…';
    modalState.cancel.disabled = true;
    modalState.error.hidden = true;
    try {
      await onOk();
      modalState.busy = false;
      closeModal();
    } catch (err) {
      modalState.busy = false;
      modalState.ok.disabled = false;
      modalState.ok.textContent = originalText;
      modalState.cancel.disabled = false;
      modalState.error.textContent = (err && err.message) || '操作失败，请重试。';
      modalState.error.hidden = false;
    }
  }

  /* --------------------------- 配置与状态 --------------------------- */

  const CAP = {
    config: null,
    ready: null,
    ocrAvailable: null,
    structuredConfigured: null,
    ocrModel: '',
    llmModel: '',
    current: null,
    presets: [],
    extraction: null,
    extractionSupported: false,
    supportsVision: null,
    supportsText: null,
    error: null,
  };

  const CONFIG_HOOKS = [];

  function onConfigChange(handler) {
    if (typeof handler === 'function') CONFIG_HOOKS.push(handler);
  }

  function runConfigHooks() {
    for (const handler of CONFIG_HOOKS) {
      try { handler(); } catch (err) { /* 页面局部刷新失败不影响状态条 */ }
    }
  }

  async function refreshConfigUI() {
    const config = await api('/api/config');
    const info = setupConfigUI(config, null);
    runConfigHooks();
    return info;
  }

  function extractionModes() {
    const raw = CAP.extraction && Array.isArray(CAP.extraction.modes) && CAP.extraction.modes.length
      ? CAP.extraction.modes
      : DEFAULT_EXTRACTION_MODES;
    return raw.map((mode) => {
      const id = String(mode.id);
      return {
        id,
        label: mode.label || MODE_LABELS[id] || id,
        requires_vision: mode.requires_vision != null
          ? Boolean(mode.requires_vision)
          : (id === 'vlm' || id === 'dual'),
      };
    });
  }

  function defaultExtractionMode() {
    return (CAP.extraction && CAP.extraction.default) || 'ocr_llm';
  }

  function modeMeta(id) {
    const key = String(id);
    return extractionModes().find((mode) => mode.id === key) || {
      id: key,
      label: MODE_LABELS[key] || key,
      requires_vision: key === 'vlm' || key === 'dual',
    };
  }

  function modeRequiresOcr(id) {
    return String(id) !== 'vlm';
  }

  function modeRequiresVision(id) {
    return Boolean(modeMeta(id).requires_vision);
  }

  function modeRequiresText(id) {
    const key = String(id);
    return key === 'ocr_llm' || key === 'dual';
  }

  function modeAvailable(id) {
    if (CAP.structuredConfigured === false) return false;
    if (modeRequiresOcr(id) && CAP.ocrAvailable === false) return false;
    if (modeRequiresVision(id) && CAP.supportsVision === false) return false;
    if (modeRequiresText(id) && CAP.supportsText === false) return false;
    return true;
  }

  function modeBlockReason(id) {
    if (CAP.structuredConfigured === false) {
      return `结构化模型未配置（${CAP.llmModel || '未选择'}），请点击「模型设置」填写 API Key`;
    }
    if (modeRequiresOcr(id) && CAP.ocrAvailable === false) {
      return '本地 OCR 环境未就绪，请安装并配置 PaddleOCR MCP（OCR_PYTHON）';
    }
    if (modeRequiresVision(id) && CAP.supportsVision === false) {
      return '当前模型不支持图片直读，请点击「模型设置」切换视觉模型';
    }
    if (modeRequiresText(id) && CAP.supportsText === false) {
      return '当前模型不支持文本结构化，请点击「模型设置」切换文本模型';
    }
    return '';
  }

  function modeHintLabel(id) {
    if (CAP.structuredConfigured === false) return '未配置';
    if (modeRequiresOcr(id) && CAP.ocrAvailable === false) return '需 OCR';
    if (modeRequiresVision(id) && CAP.supportsVision === false) return '需视觉模型';
    if (modeRequiresText(id) && CAP.supportsText === false) return '需文本模型';
    return '不可用';
  }

  function chooseAvailableMode(preferred) {
    const candidates = [preferred, defaultExtractionMode(), ...extractionModes().map((mode) => mode.id), 'ocr_llm'];
    for (const id of candidates) {
      if (id && modeAvailable(id)) return String(id);
    }
    return String(preferred || defaultExtractionMode() || 'ocr_llm');
  }

  function recognitionReady() {
    return modeAvailable(R.mode || defaultExtractionMode());
  }

  function recognitionBlockReason() {
    return modeBlockReason(R.mode || defaultExtractionMode());
  }

  function restructureReady() {
    return CAP.structuredConfigured !== false && CAP.supportsText !== false;
  }

  function restructureBlockReason() {
    if (CAP.structuredConfigured === false) return '结构化模型未配置';
    if (CAP.supportsText === false) return '当前模型不支持文本结构化，请切换文本模型';
    return '';
  }

  function setupConfigUI(config, configError) {
    const strip = byId('capability-strip');
    const ocrDot = byId('ocr-dot');
    const ocrStatus = byId('ocr-status');
    const structDot = byId('struct-dot');
    const structStatus = byId('struct-status');
    const capNote = byId('cap-note');
    const chipText = byId('provider-text');
    const chipDot = byId('provider-dot');
    const chip = byId('provider-chip');
    const banner = byId('config-banner');
    const bannerSettings = byId('banner-settings');
    const privacy = byId('privacy-note');
    const settingsButton = byId('model-settings');

    if (config) {
      const ocr = config.ocr || null;
      const llm = config.llm || null;
      const current = (llm && llm.current) || config.vlm || {};
      const presets = llm && Array.isArray(llm.presets) ? llm.presets : [];
      const extraction = config.extraction || null;
      const ocrAvailable = ocr ? ocr.available !== false : null;
      const structuredConfigured = current.configured != null
        ? Boolean(current.configured)
        : Boolean(config.vlm && config.vlm.configured);
      const ocrModel = (ocr && (ocr.model || (ocr.mode === 'fake' ? 'Fake OCR' : ''))) || '本地 OCR';
      const llmModel = current.model || (config.vlm && config.vlm.model) ||
        current.provider || '文本模型';
      const currentPreset = presets.find((preset) => String(preset.id) === String(current.provider)) || null;
      const supportsVision = current.supports_vision != null
        ? Boolean(current.supports_vision)
        : (currentPreset && currentPreset.supports_vision != null
          ? Boolean(currentPreset.supports_vision) : null);
      const supportsText = current.supports_text != null
        ? Boolean(current.supports_text)
        : (currentPreset && currentPreset.supports_text != null
          ? Boolean(currentPreset.supports_text) : null);

      CAP.config = config;
      CAP.ocrAvailable = ocrAvailable;
      CAP.structuredConfigured = structuredConfigured;
      CAP.ocrModel = ocrModel;
      CAP.llmModel = llmModel;
      CAP.current = current;
      CAP.presets = presets;
      CAP.extraction = extraction;
      CAP.extractionSupported = Boolean(extraction && Array.isArray(extraction.modes) && extraction.modes.length);
      CAP.supportsVision = supportsVision;
      CAP.supportsText = supportsText;
      CAP.error = null;

      const anyMode = extractionModes().some((mode) => modeAvailable(mode.id));
      CAP.ready = anyMode;

      if (ocrDot) {
        ocrDot.className = `dot ${ocrAvailable === false ? 'dot-danger' : ocrAvailable === null ? 'dot-pending' : 'dot-ok'}`;
      }
      if (ocrStatus) {
        ocrStatus.textContent = ocrAvailable === false
          ? `${ocrModel} 未就绪`
          : ocrAvailable === null ? `${ocrModel} 状态未知` : `${ocrModel} 就绪`;
      }
      if (structDot) {
        structDot.className = `dot ${structuredConfigured ? 'dot-ok' : 'dot-danger'}`;
      }
      if (structStatus) {
        structStatus.textContent = `${llmModel} ${structuredConfigured ? '已配置' : '未配置'}`;
      }

      const capabilityIssue = !structuredConfigured || ocrAvailable === false || !anyMode;
      if (strip) strip.classList.toggle('is-blocked', capabilityIssue);
      if (capNote) {
        capNote.hidden = false;
        if (!structuredConfigured || !anyMode) capNote.textContent = '识别已停用';
        else if (ocrAvailable === false) capNote.textContent = 'OCR 未就绪，视觉直读可用';
        else capNote.textContent = '默认本地识别；视觉直读会上传图片';
      }

      if (banner) {
        banner.hidden = !capabilityIssue;
        if (capabilityIssue) {
          const strong = banner.querySelector('strong');
          const copy = banner.querySelector('.banner-copy > span');
          let title = '识别服务未就绪。';
          if (!structuredConfigured) title = '结构化模型未配置，识别功能已停用。';
          else if (ocrAvailable === false && !anyMode) title = '识别服务未就绪，识别功能已停用。';
          else if (ocrAvailable === false) title = '本地 OCR 未就绪。';
          if (strong) strong.textContent = title;
          const hints = [];
          if (ocrAvailable === false) {
            hints.push('安装 PaddleOCR MCP 环境并在 .env 设置 OCR_PYTHON（或临时使用 OCR_MODE=fake 演示）。');
            hints.push(anyMode
              ? 'ocr_llm / 双读暂不可用；可在「识别方式」中切换视觉直读。'
              : '当前模型也不支持视觉直读，请切换视觉模型。');
          }
          if (!structuredConfigured) {
            hints.push('点击「模型设置」选择服务商并填写 API Key，或在 .env 设置 LLM_API_KEY 后重启服务。');
          }
          if (!anyMode && structuredConfigured && ocrAvailable !== false) {
            hints.push('当前没有可用的识别方式，请检查模型能力与 OCR 配置。');
          }
          if (copy) copy.textContent = hints.join(' ');
        }
      }
      if (bannerSettings) {
        bannerSettings.hidden = !(!structuredConfigured || supportsVision === false);
      }

      if (chipText) chipText.textContent = '仅本机运行';
      if (chipDot) chipDot.className = `dot ${anyMode ? 'dot-ok' : 'dot-danger'}`;
      if (chip) {
        chip.title = '服务仅监听本机；图片是否上传取决于所选识别方式。';
      }
      if (privacy) {
        privacy.textContent = '数据与密钥只保存在本机 · 仅监听 127.0.0.1';
      }
      if (settingsButton) {
        settingsButton.title = `结构化模型：${llmModel}${structuredConfigured ? '' : '（未配置）'}` +
          `${supportsVision === false ? ' · 不支持图片直读' : ''} · 点击设置`;
      }

      const limit = byId('upload-limit');
      if (limit) {
        const maxMb = config.limits && config.limits.max_upload_mb;
        const maxPages = config.limits && config.limits.max_pdf_pages;
        limit.textContent = `${maxMb ? `单个文件 ≤ ${maxMb} MB` : '单个文件大小受限'} · ` +
          `${maxPages ? `PDF ≤ ${maxPages} 页` : 'PDF 页数受限'}`;
      }
      return {
        configured: anyMode,
        ocrAvailable,
        structuredConfigured,
        supportsVision,
        supportsText,
        anyMode,
        ocrModel,
        llmModel,
      };
    }

    CAP.config = null;
    CAP.ready = null;
    CAP.ocrAvailable = null;
    CAP.structuredConfigured = null;
    CAP.extraction = null;
    CAP.extractionSupported = false;
    CAP.supportsVision = null;
    CAP.supportsText = null;
    CAP.error = configError || null;
    if (ocrDot) ocrDot.className = 'dot dot-danger';
    if (ocrStatus) ocrStatus.textContent = '状态未知';
    if (structDot) structDot.className = 'dot dot-danger';
    if (structStatus) structStatus.textContent = '状态未知';
    if (strip) strip.classList.add('is-blocked');
    if (capNote) {
      capNote.hidden = false;
      capNote.textContent = '无法读取服务配置';
    }
    if (chipText) chipText.textContent = '配置未知';
    if (chipDot) chipDot.className = 'dot dot-danger';
    if (chip) chip.title = '无法读取 /api/config';
    if (bannerSettings) bannerSettings.hidden = true;
    if (banner) {
      banner.hidden = false;
      const strong = banner.querySelector('strong');
      const copy = banner.querySelector('.banner-copy > span');
      if (strong) strong.textContent = '无法读取服务配置。';
      if (copy) {
        copy.textContent = (configError && configError.message) ||
          '请确认本地服务正在运行后刷新页面。上传与已有批次仍可使用。';
      }
    }
    return { configured: null, ocrAvailable: null, structuredConfigured: null, ocrModel: '', llmModel: '' };
  }

  /* --------------------------- 模型设置 --------------------------- */

  function setupModelSettingsButton() {
    for (const id of ['model-settings', 'banner-settings']) {
      const button = byId(id);
      if (!button) continue;
      button.addEventListener('click', openModelSettings);
    }
  }

  async function openModelSettings() {
    const trigger = byId('model-settings');
    if (trigger) trigger.disabled = true;
    try {
      const config = await api('/api/config');
      setupConfigUI(config, null);
      runConfigHooks();
      const form = buildSettingsForm(config);
      openModal({
        title: '模型设置',
        body: form.root,
        okText: '保存',
        initialFocus: form.providerSelect,
        onOk: form.save,
      });
    } catch (err) {
      toast(err.message || '无法读取模型配置', 'error', 6000);
    } finally {
      if (trigger) trigger.disabled = false;
    }
  }

  function buildSettingsForm(config) {
    const llm = config.llm || {};
    const current = llm.current || config.vlm || {};
    const presets = Array.isArray(llm.presets) ? llm.presets : [];
    const root = make('div', 'settings-form');
    const currentPreset = presets.find((preset) => preset && String(preset.id) === String(current.provider)) || null;

    function capabilityOf(entity) {
      const text = Boolean(entity && entity.supports_text === true);
      const vision = Boolean(entity && entity.supports_vision === true);
      if (text && vision) return '文本+视觉';
      if (vision) return '视觉';
      if (text) return '文本';
      return '能力未标注';
    }

    const currentLine = make('p', 'settings-current');
    currentLine.append(document.createTextNode('当前：'));
    currentLine.append(make('strong', null, `${current.provider || '—'} / ${current.model || '—'}`));
    currentLine.append(document.createTextNode(` · ${capabilityOf(currentPreset || current)}`));
    if (current.configured === false) currentLine.append(document.createTextNode(' · 未配置密钥'));
    root.append(currentLine);

    function labelledField(labelText, control, hintText) {
      const field = make('label', 'field');
      field.append(make('span', 'field-label', labelText));
      field.append(control);
      if (hintText) field.append(make('span', 'field-hint', hintText));
      return field;
    }

    const providerSelect = make('select');
    providerSelect.id = 'ms-provider';
    providerSelect.setAttribute('aria-label', '服务商');
    const known = new Set();
    for (const preset of presets) {
      if (!preset || preset.id == null || known.has(String(preset.id))) continue;
      const option = document.createElement('option');
      option.value = String(preset.id);
      option.textContent = `${preset.label || String(preset.id)} · ${capabilityOf(preset)}`;
      providerSelect.append(option);
      known.add(String(preset.id));
    }
    if (current.provider && !known.has(String(current.provider))) {
      const option = document.createElement('option');
      option.value = String(current.provider);
      option.textContent = `${current.provider}（当前） · ${capabilityOf(current)}`;
      providerSelect.append(option);
      known.add(String(current.provider));
    }
    if (!known.has('custom')) {
      const option = document.createElement('option');
      option.value = 'custom';
      option.textContent = '自定义 / 其他';
      providerSelect.append(option);
    }
    providerSelect.value = current.provider
      ? String(current.provider)
      : (presets[0] && presets[0].id != null ? String(presets[0].id) : 'custom');
    const providerHint = make('span', 'field-hint', '');
    const providerField = make('label', 'field');
    providerField.append(make('span', 'field-label', '服务商'), providerSelect, providerHint);
    root.append(providerField);

    const modelInput = make('input');
    modelInput.type = 'text';
    modelInput.id = 'ms-model';
    modelInput.setAttribute('list', 'ms-models');
    modelInput.autocomplete = 'off';
    modelInput.spellcheck = false;
    modelInput.placeholder = '例如 deepseek-chat';
    modelInput.value = current.model || '';
    const modelList = make('datalist');
    modelList.id = 'ms-models';
    const modelHint = make('span', 'field-hint', '');
    const modelField = make('label', 'field');
    modelField.append(make('span', 'field-label', '模型'));
    modelField.append(modelInput, modelList, modelHint);
    root.append(modelField);

    const baseUrlInput = make('input');
    baseUrlInput.type = 'text';
    baseUrlInput.id = 'ms-base-url';
    baseUrlInput.autocomplete = 'off';
    baseUrlInput.spellcheck = false;
    baseUrlInput.placeholder = 'https://api.example.com/v1';
    baseUrlInput.value = current.base_url || '';
    root.append(labelledField('接口地址', baseUrlInput, '切换服务商时自动填充；自定义服务商时必填。'));

    const keyInput = make('input');
    keyInput.type = 'password';
    keyInput.id = 'ms-api-key';
    keyInput.autocomplete = 'new-password';
    keyInput.spellcheck = false;
    keyInput.placeholder = '已保存则留空不修改';
    const keyHint = make('span', 'field-hint', '');
    const keyField = make('label', 'field');
    keyField.append(make('span', 'field-label', 'API Key'));
    keyField.append(keyInput, keyHint);
    root.append(keyField);

    const ocr = config.ocr || {};
    const ocrModels = Array.isArray(ocr.models)
      ? ocr.models.filter((item) => item && item.id != null && String(item.id))
      : [];
    const ocrSelect = make('select');
    ocrSelect.id = 'ms-ocr-model';
    ocrSelect.disabled = ocr.mode === 'fake' || !ocrModels.length;
    for (const item of ocrModels) {
      const option = document.createElement('option');
      const id = String(item.id);
      const label = item.label || id;
      const description = item.description ? String(item.description) : '';
      option.value = id;
      option.textContent = description ? `${label} — ${description}` : label;
      ocrSelect.append(option);
    }
    if (ocr.model != null) ocrSelect.value = String(ocr.model);
    if (!ocrSelect.value && ocrSelect.options.length) ocrSelect.selectedIndex = 0;
    const initialOcrModel = ocr.model != null ? String(ocr.model) : '';
    const ocrHint = ocr.mode === 'fake'
      ? '演示模式不使用真实模型。'
      : (!ocrModels.length ? '服务未返回可用 OCR 模型。' : '仅影响本地 OCR 识别，不改变视觉模型。');
    root.append(labelledField('本地 OCR 模型', ocrSelect, ocrHint));

    const testRow = make('div', 'settings-test-row');
    const testButton = make('button', 'btn btn-secondary btn-sm', '测试连接');
    testButton.type = 'button';
    const testResult = make('span', 'settings-result', '');
    testRow.append(testButton, testResult);
    root.append(testRow);

    const note = make('p', 'settings-note');
    note.textContent = '本地 OCR 模式不上传图片；视觉直读 / 双读会把图片发送给所选模型。密钥只保存在本机，不回显、不写入浏览器存储。';
    root.append(note);

    function findPreset(id) {
      return presets.find((preset) => preset && String(preset.id) === String(id)) || null;
    }

    function fillModels(models) {
      clear(modelList);
      for (const model of models || []) {
        if (model == null) continue;
        const option = document.createElement('option');
        option.value = String(model);
        modelList.append(option);
      }
    }

    function updateKeyHint() {
      const preset = findPreset(providerSelect.value);
      if (preset && preset.configured) {
        keyHint.textContent = '该服务商已保存密钥，留空表示不修改。';
      } else if (preset && preset.requires_key === false) {
        keyHint.textContent = '该服务商不需要 API Key。';
      } else {
        keyHint.textContent = '该服务商尚未配置密钥，请填写 API Key。';
      }
    }

    function updatePresetHints() {
      const preset = findPreset(providerSelect.value);
      const entity = preset || (String(providerSelect.value) === String(current.provider || '') ? current : null);
      const capability = capabilityOf(entity);
      providerHint.textContent = `选中预设能力：${capability}。切换预设会自动填充地址与建议模型。`;
      const vision = entity && entity.supports_vision != null ? Boolean(entity.supports_vision) : null;
      const base = '可从建议中选择，也可以直接输入任意模型名称。';
      if (vision === true) {
        modelHint.textContent = `${base} 该预设支持图片直读，vlm / dual 可用。`;
      } else if (vision === false) {
        modelHint.textContent = `${base} 该预设不支持图片直读，vlm / dual 不可用。`;
      } else {
        modelHint.textContent = `${base} 该预设未标注视觉能力，vlm / dual 是否可用以实际配置为准。`;
      }
    }

    function applyPreset(initial) {
      const preset = findPreset(providerSelect.value);
      const isCurrent = String(providerSelect.value) === String(current.provider || '');
      fillModels(preset && preset.models);
      if (initial) {
        if (!modelInput.value && preset && Array.isArray(preset.models) && preset.models.length) {
          modelInput.value = String(preset.models[0]);
        }
        if (!baseUrlInput.value && preset && preset.base_url) {
          baseUrlInput.value = preset.base_url;
        }
      } else if (preset) {
        if (Array.isArray(preset.models) && preset.models.length) {
          modelInput.value = String(preset.models[0]);
        }
        baseUrlInput.value = preset.base_url || '';
      } else if (isCurrent) {
        modelInput.value = current.model || '';
        baseUrlInput.value = current.base_url || '';
      } else if (providerSelect.value === 'custom') {
        baseUrlInput.value = '';
      }
      updateKeyHint();
      updatePresetHints();
    }

    providerSelect.addEventListener('change', () => applyPreset(false));
    applyPreset(true);

    function setResult(ok, message) {
      testResult.className = 'settings-result' +
        (ok === true ? ' is-ok' : ok === false ? ' is-error' : '');
      testResult.textContent = message || '';
    }

    for (const control of [providerSelect, modelInput, baseUrlInput, keyInput]) {
      control.addEventListener('input', () => setResult(null, ''));
      control.addEventListener('change', () => setResult(null, ''));
    }

    function collect() {
      const provider = providerSelect.value;
      const model = modelInput.value.trim();
      const baseUrl = baseUrlInput.value.trim();
      const apiKey = keyInput.value.trim();
      const selectedOcrModel = ocrSelect.disabled ? '' : ocrSelect.value;
      const ocrModel = selectedOcrModel && selectedOcrModel !== initialOcrModel
        ? selectedOcrModel
        : null;
      if (!provider) throw new Error('请选择服务商');
      if (!model) throw new Error('请填写模型名称');
      if (provider === 'custom' && !baseUrl) throw new Error('自定义服务商必须填写接口地址');
      return { provider, model, base_url: baseUrl, api_key: apiKey, ocr_model: ocrModel };
    }

    testButton.addEventListener('click', async () => {
      let payload;
      try {
        payload = collect();
      } catch (err) {
        setResult(false, err.message);
        return;
      }
      const original = testButton.textContent;
      testButton.disabled = true;
      testButton.textContent = '测试中…';
      setResult(null, '正在连接…');
      try {
        const testPayload = {
          provider: payload.provider,
          model: payload.model,
          base_url: payload.base_url,
          api_key: payload.api_key,
        };
        const response = await api('/api/settings/llm/test', {
          method: 'POST',
          body: testPayload,
        });
        const failed = Boolean(response &&
          (response.ok === false || response.success === false || response.status === 'error'));
        let message = response && (response.message || response.detail);
        if (!message && response && typeof response.error === 'string') message = response.error;
        setResult(!failed, message || (failed ? '连接失败' : '连接成功'));
      } catch (err) {
        setResult(false, err.message || '连接失败');
      } finally {
        testButton.disabled = false;
        testButton.textContent = original;
      }
    });

    async function save() {
      let payload;
      try {
        payload = collect();
      } catch (err) {
        setResult(false, err.message);
        throw err;
      }
      await api('/api/settings/llm', { method: 'PUT', body: payload });
      try {
        await refreshConfigUI();
      } catch (err) {
        toast(`设置已保存，但刷新状态失败：${err.message}`, 'warn', 6000);
      }
      toast('模型设置已保存', 'ok');
    }

    return { root, save, providerSelect };
  }

  /* --------------------------- 数据库设置 --------------------------- */

  const DB_BACKEND_FALLBACK = [
    { id: 'sqlite', label: 'SQLite' },
    { id: 'mysql', label: 'MySQL' },
    { id: 'postgresql', label: 'PostgreSQL' },
  ];

  const DB_COUNT_LABELS = {
    batches: '批次',
    pages: '页面',
    categories: '分类',
    draft_items: '草稿',
    items: '条目',
    menu_items: '条目',
  };

  const DB_HOOKS = [];

  function onDatabaseSwitch(handler) {
    if (typeof handler === 'function') DB_HOOKS.push(handler);
  }

  const dbState = {
    root: null,
    body: null,
    error: null,
    cancel: null,
    save: null,
    prevFocus: null,
    form: null,
    busy: false,
  };

  function setupDatabaseSettingsButton() {
    const button = byId('db-settings');
    if (!button) return;
    button.addEventListener('click', openDatabaseSettings);
  }

  function setupDatabaseModal() {
    const root = byId('db-modal');
    if (!root) return;
    dbState.root = root;
    dbState.body = byId('db-body');
    dbState.error = byId('db-modal-error');
    dbState.cancel = byId('db-cancel');
    dbState.save = byId('db-save');

    dbState.cancel.addEventListener('click', () => {
      if (!dbState.busy) closeDatabaseModal();
    });
    dbState.save.addEventListener('click', saveDatabaseSettings);
    dbState.body.addEventListener('submit', (event) => {
      // 回车不直接触发迁移，必须显式点击「保存并切换」。
      event.preventDefault();
    });
    root.addEventListener('mousedown', (event) => {
      if (event.target === root && !dbState.busy) closeDatabaseModal();
    });
    document.addEventListener('keydown', (event) => {
      if (!dbState.root || dbState.root.hidden) return;
      if (event.key === 'Escape' && !dbState.busy) {
        event.preventDefault();
        closeDatabaseModal();
        return;
      }
      if (event.key === 'Tab') trapDatabaseFocus(event);
    });
  }

  function trapDatabaseFocus(event) {
    const focusables = Array.from(
      dbState.root.querySelectorAll(
        'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'
      )
    ).filter((el) => !el.disabled && !el.hidden && el.offsetParent !== null);
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  async function openDatabaseSettings() {
    const trigger = byId('db-settings');
    if (!trigger || trigger.disabled) return;
    trigger.disabled = true;
    try {
      const data = await api('/api/settings/database');
      const form = buildDatabaseForm(data || {});
      dbState.form = form;
      clear(dbState.body);
      dbState.body.append(form.root);
      dbState.error.hidden = true;
      dbState.error.textContent = '';
      setDatabaseBusy(false);
      dbState.prevFocus = trigger;
      dbState.root.hidden = false;
      document.body.classList.add('modal-open');
      updateDatabaseButtonTitle(data);
      window.requestAnimationFrame(() => {
        if (form.backendSelect && typeof form.backendSelect.focus === 'function') {
          form.backendSelect.focus();
        }
      });
    } catch (err) {
      toast(err.message || '无法读取数据库设置', 'error', 6000);
    } finally {
      trigger.disabled = false;
    }
  }

  function closeDatabaseModal() {
    if (!dbState.root) return;
    dbState.root.hidden = true;
    dbState.busy = false;
    if (dbState.body) clear(dbState.body);
    dbState.form = null;
    if (!modalState.root || modalState.root.hidden) {
      document.body.classList.remove('modal-open');
    }
    const previous = dbState.prevFocus;
    dbState.prevFocus = null;
    if (previous && typeof previous.focus === 'function' && previous.isConnected) {
      try { previous.focus(); } catch (err) { /* 元素已移除 */ }
    }
  }

  function setDatabaseBusy(busy) {
    dbState.busy = Boolean(busy);
    if (!dbState.root) return;
    if (dbState.form) dbState.form.setDisabled(dbState.busy);
    if (dbState.cancel) dbState.cancel.disabled = dbState.busy;
    if (dbState.save) {
      dbState.save.disabled = dbState.busy;
      dbState.save.textContent = dbState.busy ? '切换中…' : '保存并切换';
    }
  }

  function setDatabaseError(message) {
    if (!dbState.error) return;
    const text = message ? String(message) : '';
    dbState.error.textContent = text;
    dbState.error.hidden = !text;
  }

  async function saveDatabaseSettings() {
    if (!dbState.form || dbState.busy) return;
    let payload;
    try {
      payload = dbState.form.collect();
    } catch (err) {
      setDatabaseError(err.message);
      return;
    }
    const backendLabel = dbState.form.backendLabel();
    dbState.form.clearTest();
    setDatabaseError('');
    setDatabaseBusy(true);
    let result;
    try {
      result = await api('/api/settings/database', {
        method: 'PUT',
        body: Object.assign({}, payload, { migrate: true }),
      });
    } catch (err) {
      setDatabaseBusy(false);
      setDatabaseError(databaseErrorMessage(err));
      return;
    }
    setDatabaseBusy(false);
    closeDatabaseModal();

    let summary = `已切换到 ${backendLabel}`;
    const migrated = migratedText(result && result.migrated);
    if (migrated) summary += `，迁移 ${migrated}`;
    if (result && result.backup) {
      summary += `；原数据已备份至 ${result.backup}`;
    }
    toast(summary, 'ok', 7000);
    await runDatabaseSwitchHooks(result);
  }

  function migratedText(migrated) {
    if (typeof migrated === 'number' && Number.isFinite(migrated)) return `${migrated} 行`;
    if (!migrated || typeof migrated !== 'object') return '';
    const rows = Object.values(migrated).filter((value) => typeof value === 'number');
    if (!rows.length) return '';
    const total = rows.reduce((sum, value) => sum + value, 0);
    return `${total} 行`;
  }

  async function runDatabaseSwitchHooks(result) {
    if (!DB_HOOKS.length) {
      window.setTimeout(() => window.location.reload(), 900);
      return;
    }
    for (const handler of DB_HOOKS) {
      try {
        await handler(result);
      } catch (err) {
        toast(`已切换，但刷新页面数据失败：${err.message || '未知错误'}`, 'warn', 7000);
      }
    }
  }

  function databaseErrorMessage(err) {
    const message = (err && err.message) || '切换失败，请重试。';
    if (err && err.code === 'database_busy') {
      return `有识别任务正在进行，暂时无法切换：${message}`;
    }
    if (err && err.code === 'database_not_empty') {
      return `目标数据库非空，请换一个空库后重试：${message}`;
    }
    return message;
  }

  function databaseBackends(data) {
    const raw = data && Array.isArray(data.backends) ? data.backends : [];
    const list = [];
    const seen = new Set();
    for (const item of raw) {
      if (!item || item.id == null) continue;
      const id = String(item.id);
      if (!id || seen.has(id)) continue;
      seen.add(id);
      list.push({ id, label: item.label || id });
    }
    return list.length ? list : DB_BACKEND_FALLBACK.slice();
  }

  function databaseBackendLabel(id, backends) {
    const key = String(id || 'sqlite');
    const list = Array.isArray(backends) ? backends : DB_BACKEND_FALLBACK;
    const found = list.find((item) => String(item.id) === key);
    if (found) return found.label || key;
    const fallback = DB_BACKEND_FALLBACK.find((item) => item.id === key);
    return fallback ? fallback.label : key;
  }

  function isSqliteBackend(id) {
    return /sqlite/i.test(String(id || ''));
  }

  function defaultDatabasePort(id) {
    const key = String(id || '');
    if (/mysql|maria/i.test(key)) return '3306';
    if (/postgres|pgsql/i.test(key)) return '5432';
    return '';
  }

  function databaseCounts(data) {
    const counts = data && data.table_counts;
    if (!counts || typeof counts !== 'object') return [];
    const rows = [];
    for (const [key, value] of Object.entries(counts)) {
      if (typeof value !== 'number' || !Number.isFinite(value)) continue;
      rows.push({ label: DB_COUNT_LABELS[key] || key, value });
    }
    return rows;
  }

  function updateDatabaseButtonTitle(data) {
    const button = byId('db-settings');
    if (!button || !data) return;
    const label = databaseBackendLabel(data.backend, databaseBackends(data));
    const suffix = isSqliteBackend(data.backend) && data.sqlite_path ? ` · ${data.sqlite_path}` : '';
    button.title = `当前数据库：${label}${suffix} · 点击设置`;
  }

  function buildDatabaseForm(data) {
    const backends = databaseBackends(data);
    const currentBackend = String(data.backend || (backends[0] && backends[0].id) || 'sqlite');
    const root = make('div', 'settings-form');

    const countRows = databaseCounts(data);
    const currentLine = make('p', 'settings-current db-current');
    const currentMain = make('span');
    currentMain.append(document.createTextNode('当前：'));
    currentMain.append(make('strong', null, databaseBackendLabel(currentBackend, backends)));
    if (isSqliteBackend(currentBackend) && data.sqlite_path) {
      currentMain.append(document.createTextNode(' · '));
      currentMain.append(make('span', 'mono', data.sqlite_path));
    } else if (!isSqliteBackend(currentBackend) && (data.host || data.database)) {
      const place = [data.host, data.port].filter((part) => part != null && part !== '').join(':');
      currentMain.append(document.createTextNode(
        ` · ${place}/${data.database || ''}`
      ));
    }
    currentLine.append(currentMain);
    if (countRows.length) {
      currentLine.append(make(
        'span',
        'db-counts',
        countRows.map((row) => `${row.label} ${row.value}`).join(' · ')
      ));
    }
    root.append(currentLine);

    const backendSelect = make('select');
    backendSelect.id = 'db-backend';
    const known = new Set();
    for (const backend of backends) {
      const option = document.createElement('option');
      option.value = backend.id;
      option.textContent = backend.label;
      backendSelect.append(option);
      known.add(backend.id);
    }
    if (!known.has(currentBackend)) {
      const option = document.createElement('option');
      option.value = currentBackend;
      option.textContent = databaseBackendLabel(currentBackend, null);
      backendSelect.append(option);
    }
    backendSelect.value = currentBackend;
    const backendField = make('label', 'field');
    backendField.append(
      make('span', 'field-label', '数据库类型'),
      backendSelect,
      make('span', 'field-hint', '选择目标数据库；切换类型后端口会自动填入默认值。')
    );
    root.append(backendField);

    const sqliteBox = make('div', 'db-file');
    const sqliteHead = make('div', 'db-file-head');
    sqliteHead.append(make('span', 'field-label', 'SQLite 文件（当前）'));
    sqliteBox.append(sqliteHead);
    sqliteBox.append(make('code', 'db-path', data.sqlite_path || '服务端尚未返回 .db 路径'));
    sqliteBox.append(make('span', 'field-hint',
      '这是最终交付格式：.db 文件可直接交付或归档；本地文件无需填写连接信息。'));
    root.append(sqliteBox);

    function textField(labelText, id, options = {}) {
      const input = make('input');
      input.type = options.type || 'text';
      input.id = id;
      input.autocomplete = options.autocomplete || 'off';
      input.spellcheck = false;
      if (options.inputMode) input.inputMode = options.inputMode;
      if (options.maxLength) input.maxLength = options.maxLength;
      if (options.placeholder) input.placeholder = options.placeholder;
      if (options.value != null) input.value = String(options.value);
      const field = make('label', `field${options.wide ? ' is-wide' : ''}`);
      field.append(make('span', 'field-label', labelText), input);
      const hint = options.hint ? make('span', 'field-hint', options.hint) : null;
      if (hint) field.append(hint);
      return { field, input, hint };
    }

    const fields = make('div', 'db-fields');
    const selectedDefaultPort = defaultDatabasePort(currentBackend);
    const hostField = textField('主机', 'db-host', {
      placeholder: /postgres/i.test(currentBackend) ? 'localhost' : '127.0.0.1',
      value: data.host || '',
      maxLength: 255,
    });
    const portField = textField('端口', 'db-port', {
      placeholder: selectedDefaultPort || '3306',
      value: data.port || selectedDefaultPort || '',
      inputMode: 'numeric',
      maxLength: 5,
    });
    const dbField = textField('数据库名', 'db-name', {
      placeholder: 'menu2db',
      value: data.database || '',
      wide: true,
      maxLength: 128,
    });
    const userField = textField('用户名', 'db-user', {
      placeholder: /mysql/i.test(currentBackend) ? 'root' : /postgres/i.test(currentBackend) ? 'postgres' : '用户名',
      value: data.username || '',
      maxLength: 128,
    });
    const passwordField = textField('密码', 'db-password', {
      type: 'password',
      autocomplete: 'new-password',
      maxLength: 500,
    });
    passwordField.input.value = '';
    passwordField.hint = make('span', 'field-hint', '');
    passwordField.field.append(passwordField.hint);
    fields.append(
      hostField.field,
      portField.field,
      dbField.field,
      userField.field,
      passwordField.field
    );
    root.append(fields);

    const testRow = make('div', 'settings-test-row');
    const testButton = make('button', 'btn btn-secondary btn-sm', '测试连接');
    testButton.type = 'button';
    testButton.id = 'db-test';
    const testResult = make('span', 'settings-result', '');
    testResult.setAttribute('role', 'status');
    testResult.setAttribute('aria-live', 'polite');
    testRow.append(testButton, testResult);
    root.append(testRow);

    const downloadRow = make('div', 'settings-test-row');
    const downloadLink = make('a', 'btn btn-secondary btn-sm', '下载当前 .db');
    downloadLink.href = '/api/database/export.db';
    downloadLink.setAttribute('download', '');
    downloadLink.id = 'db-download';
    downloadLink.title = '导出当前数据库的 .db 快照';
    downloadRow.append(downloadLink, make('span', 'field-hint', '导出当前数据库快照，不影响已保存配置。'));
    root.append(downloadRow);

    const warning = make('div', 'db-warning');
    const warningMark = make('span', 'db-warning-mark', '!');
    warningMark.setAttribute('aria-hidden', 'true');
    const warningText = make('span');
    warningText.append(make('strong', null, '保存并切换会先备份当前数据，'));
    warningText.append(document.createTextNode(
      '再把全部批次与价目迁移到目标空库。存在活动识别任务或目标库非空时无法切换；' +
      '错误会显示在本弹窗内，弹窗不会关闭。'
    ));
    warning.append(warningMark, warningText);
    root.append(warning);

    const note = make('p', 'settings-note');
    note.textContent = '密码只保存在本机服务端，不回显、不写入浏览器存储；留空表示沿用已保存的密码。';
    root.append(note);

    function setResult(ok, message) {
      testResult.className = 'settings-result' +
        (ok === true ? ' is-ok' : ok === false ? ' is-error' : '');
      testResult.textContent = message || '';
    }

    function clearResult() { setResult(null, ''); }

    function updatePasswordHint() {
      const backend = backendSelect.value;
      const saved = Boolean(data.password_set) && String(backend) === currentBackend;
      passwordField.input.placeholder = saved ? '已保存，留空不修改' : '请输入数据库密码';
      if (saved) {
        passwordField.hint.textContent = '该数据库已保存密码，留空表示不修改。';
      } else if (data.password_set) {
        passwordField.hint.textContent = '已切换数据库类型，需要重新填写密码。';
      } else {
        passwordField.hint.textContent = '只保存在本机，不回显。';
      }
    }

    function syncVisibility() {
      const sqlite = isSqliteBackend(backendSelect.value);
      sqliteBox.hidden = !sqlite;
      fields.hidden = sqlite;
      updatePasswordHint();
    }

    let previousBackend = currentBackend;
    backendSelect.addEventListener('change', () => {
      const next = backendSelect.value;
      const nextPort = defaultDatabasePort(next);
      const prevPort = defaultDatabasePort(previousBackend);
      const portValue = portField.input.value.trim();
      if (nextPort && (!portValue || portValue === prevPort)) {
        portField.input.value = nextPort;
      }
      hostField.input.placeholder = /postgres/i.test(next) ? 'localhost' : '127.0.0.1';
      userField.input.placeholder = /mysql/i.test(next)
        ? 'root'
        : /postgres/i.test(next) ? 'postgres' : '用户名';
      passwordField.input.value = '';
      previousBackend = next;
      clearResult();
      syncVisibility();
    });

    for (const control of [hostField.input, portField.input, dbField.input, userField.input, passwordField.input]) {
      control.addEventListener('input', clearResult);
    }

    function collect() {
      const backend = backendSelect.value;
      if (!backend) throw new Error('请选择数据库类型');
      if (isSqliteBackend(backend)) {
        return { backend, host: null, port: null, database: null, username: null, password: null };
      }
      const host = hostField.input.value.trim();
      const port = portField.input.value.trim();
      const database = dbField.input.value.trim();
      const username = userField.input.value.trim();
      const password = passwordField.input.value;
      if (!host) throw new Error('请填写数据库主机');
      if (!/^\d+$/.test(port) || Number(port) < 1 || Number(port) > 65535) {
        throw new Error('端口需为 1–65535 之间的数字');
      }
      if (!database) throw new Error('请填写数据库名');
      if (!username) throw new Error('请填写数据库用户名');
      if (!password && !(data.password_set && backend === currentBackend)) {
        throw new Error('请填写数据库密码');
      }
      return { backend, host, port: Number(port), database, username, password };
    }

    testButton.addEventListener('click', async () => {
      let payload;
      try {
        payload = collect();
      } catch (err) {
        setResult(false, err.message);
        return;
      }
      const original = testButton.textContent;
      testButton.disabled = true;
      testButton.textContent = '测试中…';
      setResult(null, '正在连接…');
      try {
        const response = await api('/api/settings/database/test', {
          method: 'POST',
          body: payload,
        });
        const ok = Boolean(response && response.ok === true);
        const message = response && response.message;
        setResult(ok, message || (ok ? '连接成功' : '连接失败'));
      } catch (err) {
        setResult(false, err.message || '连接失败');
      } finally {
        testButton.textContent = original;
        testButton.disabled = dbState.busy;
      }
    });

    function setDisabled(disabled) {
      backendSelect.disabled = disabled;
      for (const control of [hostField.input, portField.input, dbField.input, userField.input, passwordField.input]) {
        control.disabled = disabled;
      }
      testButton.disabled = disabled;
    }

    syncVisibility();

    return {
      root,
      backendSelect,
      collect,
      clearTest: clearResult,
      setDisabled,
      backendLabel: () => databaseBackendLabel(backendSelect.value, backends),
    };
  }

  /* =========================================================
   * 上传页
   * ========================================================= */

  function initUpload() {
    const state = {
      config: null,
      files: [],
      uploading: false,
      maxMB: 20,
      hasRecognizing: false,
      loadingBatches: false,
    };

    const form = byId('upload-form');
    const dropzone = byId('dropzone');
    const fileInput = byId('file-input');
    const fileList = byId('file-list');
    const titleInput = byId('batch-title');
    const autoRecognize = byId('auto-recognize');
    const uploadBtn = byId('upload-btn');
    const progressBox = byId('upload-progress');
    const progressTrack = byId('progress-track');
    const progressFill = byId('progress-fill');
    const progressLabel = byId('progress-label');
    const progressPct = byId('progress-pct');
    const batchesBody = byId('batches-body');
    const batchesTable = byId('batches-table');
    const batchesState = byId('batches-state');
    const batchesTotal = byId('batches-total');
    const modePicker = byId('mode-picker');
    const modeCards = modePicker ? Array.from(modePicker.querySelectorAll('.mode-card')) : [];
    const modeRadios = modePicker
      ? Array.from(modePicker.querySelectorAll('input[name="extract_mode"]'))
      : [];
    const modeNote = byId('mode-note');
    const modeNoteText = byId('mode-note-text');
    const modeSettings = byId('mode-settings');

    setupModal();
    setupDatabaseModal();
    setupModelSettingsButton();
    setupDatabaseSettingsButton();
    onConfigChange(() => {
      renderUploadModes();
      applyAutoRecognizeState();
    });
    onDatabaseSwitch(async () => {
      try {
        const info = await api('/api/settings/database');
        updateDatabaseButtonTitle(info);
      } catch (err) { /* 标题更新失败不影响列表刷新 */ }
      await loadConfig();
      await loadBatches({ quiet: true });
    });

    /* ---- 配置与识别方式 ---- */

    let autoDisabledByConfig = false;
    let selectedMode = null;
    let uploadModeTouched = false;

    function selectedUploadMode() {
      const checked = modeRadios.find((radio) => radio.checked);
      return checked ? checked.value : (selectedMode || defaultExtractionMode());
    }

    function renderUploadModes() {
      if (!modePicker) return;
      const preferred = !uploadModeTouched && CAP.extraction
        ? defaultExtractionMode()
        : selectedUploadMode();
      selectedMode = modeAvailable(preferred) ? String(preferred) : chooseAvailableMode(preferred);
      for (const card of modeCards) {
        const id = card.dataset.mode;
        const radio = card.querySelector('input[name="extract_mode"]');
        const available = modeAvailable(id);
        const title = card.querySelector('.mode-card-head strong');
        if (title) title.textContent = modeMeta(id).label || MODE_LABELS[id] || id;
        card.classList.toggle('is-disabled', !available);
        card.classList.toggle('is-selected', id === selectedMode);
        if (radio) {
          radio.disabled = !available;
          radio.checked = id === selectedMode;
        }
        card.title = available ? '' : (modeBlockReason(id) || '该识别方式当前不可用');
      }

      if (modeNote) {
        const missingLlm = CAP.structuredConfigured === false;
        const missingVision = CAP.supportsVision === false;
        const missingText = CAP.supportsText === false;
        const missingOcr = CAP.ocrAvailable === false;
        const anyMode = extractionModes().some((mode) => modeAvailable(mode.id));
        const notes = [];
        if (missingLlm) notes.push('结构化模型未配置，识别方式暂不可用');
        else {
          if (missingOcr) notes.push('本地 OCR 未就绪，本地 OCR / 双读不可用');
          if (missingVision) notes.push('当前模型不支持图片直读，视觉直读 / 双读不可用');
          if (missingText) notes.push('当前模型不支持文本结构化，本地 OCR / 双读不可用');
          if (!anyMode) notes.push('当前没有可用的识别方式');
        }
        const text = notes.length ? `${notes.join('；')}。` : '';
        modeNote.hidden = !text;
        if (modeNoteText) modeNoteText.textContent = text;
        if (modeSettings) modeSettings.hidden = !(missingLlm || missingVision || missingText);
      }
    }

    function applyAutoRecognizeState() {
      const mode = selectedUploadMode();
      if (!modeAvailable(mode)) {
        if (!autoRecognize.disabled) autoDisabledByConfig = true;
        autoRecognize.checked = false;
        autoRecognize.disabled = true;
        const label = autoRecognize.closest('.check');
        if (label) {
          label.title = `${modeBlockReason(mode) || '识别方式当前不可用'}；上传后可稍后配置再识别`;
        }
      } else {
        autoRecognize.disabled = false;
        if (autoDisabledByConfig) {
          autoRecognize.checked = true;
          autoDisabledByConfig = false;
        }
        const label = autoRecognize.closest('.check');
        if (label) label.title = '';
      }
    }

    async function loadConfig() {
      try {
        const config = await api('/api/config');
        state.config = config;
        setupConfigUI(config, null);
        const maxMb = Number(config && config.limits && config.limits.max_upload_mb);
        state.maxMB = Number.isFinite(maxMb) && maxMb > 0 ? maxMb : 20;
      } catch (err) {
        setupConfigUI(null, err);
      }
      renderUploadModes();
      applyAutoRecognizeState();
    }

    /* ---- 文件列表 ---- */

    function renamePasted(file) {
      const generic = !file.name || /^(image|blob|clipboard)(\.(png|jpe?g|webp))?$/i.test(file.name);
      if (!generic) return file;
      const subtype = (file.type && file.type.split('/')[1]) || 'png';
      const ext = subtype === 'jpeg' ? 'jpg' : subtype.replace(/[^a-z0-9]/gi, '') || 'png';
      const now = new Date();
      const stamp = `${now.getFullYear()}${pad2(now.getMonth() + 1)}${pad2(now.getDate())}-` +
        `${pad2(now.getHours())}${pad2(now.getMinutes())}${pad2(now.getSeconds())}`;
      pasteSeq += 1;
      const name = `粘贴截图-${stamp}-${pasteSeq}.${ext}`;
      try {
        return new File([file], name, { type: file.type || 'image/png', lastModified: Date.now() });
      } catch (err) {
        return file;
      }
    }

    function addFiles(fileListLike, options = {}) {
      const incoming = Array.from(fileListLike || []);
      if (!incoming.length) return 0;
      const maxBytes = state.maxMB * 1024 * 1024;
      const existing = new Set(state.files.map((entry) => fileKey(entry.file)));
      const rejected = [];
      let added = 0;

      for (const original of incoming) {
        const file = options.pasted ? renamePasted(original) : original;
        const mime = file.type || '';
        const isImage = mime.startsWith('image/') ||
          /\.(png|jpe?g|webp|gif|bmp|heic)$/i.test(file.name);
        const isPdf = mime === 'application/pdf' || /\.pdf$/i.test(file.name);
        if (!isImage && !isPdf) {
          rejected.push(`${file.name} 不是支持的图片或 PDF`);
          continue;
        }
        if (!file.size) {
          rejected.push(`${file.name} 是空文件`);
          continue;
        }
        if (file.size > maxBytes) {
          rejected.push(`${file.name} 超过 ${state.maxMB} MB`);
          continue;
        }
        const key = fileKey(file);
        if (existing.has(key)) continue;
        existing.add(key);
        uidSeq += 1;
        state.files.push({
          id: uidSeq,
          file,
          kind: isPdf ? 'pdf' : 'image',
          url: isImage ? URL.createObjectURL(file) : null,
        });
        added += 1;
      }

      renderFiles();
      updateUploadButton();
      if (rejected.length) {
        const head = rejected.slice(0, 2).join('；');
        const more = rejected.length > 2 ? ` 等 ${rejected.length} 个文件` : '';
        toast(`${head}${more}`, 'error', 6000);
      }
      return added;
    }

    function renderFiles() {
      clear(fileList);
      fileList.hidden = state.files.length === 0;
      for (const entry of state.files) {
        const li = make('li', 'file-item');
        const thumb = make('div', 'file-thumb');
        if (entry.kind === 'image' && entry.url) {
          const img = document.createElement('img');
          img.alt = '';
          img.src = entry.url;
          thumb.append(img);
        } else {
          thumb.classList.add('is-pdf');
          thumb.textContent = 'PDF';
        }
        const info = make('div', 'file-info');
        const name = make('span', 'file-name', entry.file.name);
        name.title = entry.file.name;
        const typeLabel = entry.kind === 'pdf'
          ? 'PDF'
          : (entry.file.type || '图片').replace('image/', '').toUpperCase();
        info.append(name);
        info.append(make('span', 'file-meta mono', `${formatBytes(entry.file.size)} · ${typeLabel}`));
        const remove = make('button', 'file-remove', '×');
        remove.type = 'button';
        remove.title = '移除';
        remove.setAttribute('aria-label', `移除 ${entry.file.name}`);
        remove.addEventListener('click', () => removeFile(entry.id));
        li.append(thumb, info, remove);
        fileList.append(li);
      }
    }

    function removeFile(id) {
      const index = state.files.findIndex((entry) => entry.id === id);
      if (index < 0) return;
      const [entry] = state.files.splice(index, 1);
      if (entry.url) URL.revokeObjectURL(entry.url);
      renderFiles();
      updateUploadButton();
    }

    function updateUploadButton() {
      const count = state.files.length;
      if (!state.uploading) {
        uploadBtn.textContent = count ? `上传 ${count} 个文件` : '上传';
      }
      uploadBtn.disabled = state.uploading || count === 0;
    }

    /* ---- 上传 ---- */

    function setProgress(pct, label) {
      const value = clamp(Math.round(pct), 0, 100);
      progressFill.style.width = `${value}%`;
      progressPct.textContent = `${value}%`;
      if (label) progressLabel.textContent = label;
    }

    function uploadWithProgress(formData) {
      return new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('POST', '/api/batches');
        xhr.responseType = 'text';
        xhr.upload.onprogress = (event) => {
          if (event.lengthComputable && event.total > 0) {
            setProgress((event.loaded / event.total) * 100, `上传中 ${Math.round((event.loaded / event.total) * 100)}%`);
          }
        };
        xhr.upload.onload = () => {
          progressTrack.classList.add('is-indeterminate');
          progressPct.hidden = true;
          progressLabel.textContent = '正在解析文件并生成页面…';
        };
        xhr.onload = () => {
          let payload = null;
          try { payload = JSON.parse(xhr.responseText); } catch (err) { payload = null; }
          if (xhr.status >= 200 && xhr.status < 300) {
            resolve(payload);
          } else {
            reject(errorFromResponse(xhr.status, payload));
          }
        };
        xhr.onerror = () => reject(new ApiError(0, {
          error: { code: 'network_error', message: '上传失败：无法连接本地服务。' },
        }));
        xhr.ontimeout = () => reject(new ApiError(0, {
          error: { code: 'timeout', message: '上传超时，请检查文件大小或稍后重试。' },
        }));
        xhr.send(formData);
      });
    }

    async function doUpload() {
      if (state.uploading || !state.files.length) return;
      state.uploading = true;
      updateUploadButton();
      uploadBtn.textContent = '上传中…';
      dropzone.setAttribute('aria-disabled', 'true');
      progressBox.hidden = false;
      progressTrack.classList.remove('is-indeterminate');
      progressPct.hidden = false;
      progressFill.style.width = '0%';
      progressPct.textContent = '0%';
      progressLabel.textContent = '准备上传…';

      const uploadMode = selectedUploadMode();
      const formData = new FormData();
      for (const entry of state.files) {
        formData.append('files[]', entry.file, entry.file.name);
      }
      const title = titleInput.value.trim();
      if (title) formData.append('title', title);
      formData.append('extract_mode', uploadMode);

      try {
        const data = await uploadWithProgress(formData);
        const batchId = data && data.batch && data.batch.id;
        if (!batchId) throw new Error('服务未返回批次编号');
        setProgress(100, '上传完成，正在打开校对页…');
        progressTrack.classList.remove('is-indeterminate');

        const chosenMode = uploadMode;
        if (autoRecognize.checked && modeAvailable(chosenMode)) {
          const recognizeBody = {};
          if (CAP.extractionSupported) recognizeBody.mode = chosenMode;
          try {
            await api(`/api/batches/${batchId}/recognize`, {
              method: 'POST',
              body: recognizeBody,
            });
          } catch (err) {
            toast(`已上传，但自动识别未启动：${err.message}`, 'warn', 6500);
          }
        }
        for (const entry of state.files) {
          if (entry.url) URL.revokeObjectURL(entry.url);
        }
        state.uploading = false;
        window.location.assign(`/batches/${batchId}`);
      } catch (err) {
        state.uploading = false;
        updateUploadButton();
        dropzone.removeAttribute('aria-disabled');
        progressTrack.classList.remove('is-indeterminate');
        progressPct.hidden = false;
        progressFill.style.width = '0%';
        progressPct.textContent = '0%';
        progressLabel.textContent = '上传失败';
        toast(err.message || '上传失败', 'error', 7000);
      }
    }

    /* ---- 批次列表 ---- */

    function renderBatchesState(title, text, action) {
      batchesTable.hidden = true;
      batchesState.hidden = false;
      const titleEl = byId('batches-state-title');
      const textEl = byId('batches-state-text');
      const actionEl = byId('batches-state-action');
      titleEl.textContent = title || '';
      textEl.textContent = text || '';
      actionEl.hidden = !action;
      actionEl.onclick = null;
      if (action) {
        actionEl.textContent = action.label;
        actionEl.onclick = action.onClick;
      }
    }

    function hideBatchesState() {
      batchesState.hidden = true;
      batchesTable.hidden = false;
    }

    function batchStatusMeta(status) {
      return BATCH_STATUS[status] || { label: status || '未知', tone: 'pending' };
    }

    function renderBatches(batches, total) {
      clear(batchesBody);
      if (!batches.length) {
        renderBatchesState('还没有批次', '上传第一份价目表，识别结果会出现在这里。');
        if (batchesTotal) batchesTotal.textContent = '本地保存，重启服务后仍在';
        return;
      }
      hideBatchesState();
      if (batchesTotal) {
        const suffix = total > batches.length ? `，显示最近 ${batches.length} 个` : '';
        batchesTotal.textContent = `本地保存 · 共 ${total} 个批次${suffix}`;
      }
      for (const batch of batches) {
        const tr = document.createElement('tr');

        const titleTd = make('td', 'cell-title');
        const link = make('a', 'row-link', batch.title || `批次 #${batch.id}`);
        link.href = `/batches/${batch.id}`;
        titleTd.append(link);
        const kind = SOURCE_KIND[batch.source_kind] || '文件';
        titleTd.append(make('div', 'row-sub', `${kind} · ${batch.page_count || 0} 页`));

        const statusTd = make('td');
        const badge = make('span', 'badge');
        const meta = batchStatusMeta(batch.status);
        setBadge(badge, meta.label, meta.tone);
        statusTd.append(badge);

        const pagesTd = make('td', 'num', batch.page_count == null ? 0 : batch.page_count);
        const rowsTd = make('td', 'num', batch.row_count == null ? 0 : batch.row_count);
        const warnTd = make('td', 'num', batch.warning_count == null ? 0 : batch.warning_count);
        if (Number(batch.warning_count) > 0) warnTd.classList.add('is-warn');

        const timeTd = make('td', 'cell-time', formatDate(batch.created_at));

        const actionsTd = make('td', 'cell-actions');
        const open = make('a', 'link-action', '校对');
        open.href = `/batches/${batch.id}`;
        const del = make('button', 'link-action is-danger', '删除');
        del.type = 'button';
        del.addEventListener('click', () => confirmDeleteBatch(batch));
        actionsTd.append(open, del);

        tr.append(titleTd, statusTd, pagesTd, rowsTd, warnTd, timeTd, actionsTd);
        batchesBody.append(tr);
      }
    }

    function confirmDeleteBatch(batch) {
      const body = make('div');
      body.append(make('p', null, `删除批次「${batch.title || `批次 #${batch.id}`}」？`));
      body.append(make('p', null, '将同时删除识别结果、草稿与原图，无法恢复。'));
      openModal({
        title: '删除批次',
        body,
        okText: '删除',
        tone: 'danger',
        onOk: async () => {
          await api(`/api/batches/${batch.id}`, { method: 'DELETE' });
          toast('批次已删除', 'ok');
          await loadBatches({ quiet: true });
        },
      });
    }

    async function loadBatches(options = {}) {
      if (state.loadingBatches) return;
      state.loadingBatches = true;
      try {
        const data = await api('/api/batches?limit=20&offset=0');
        const batches = Array.isArray(data && data.batches) ? data.batches : [];
        const total = data && data.total != null ? data.total : batches.length;
        state.hasRecognizing = batches.some((batch) => batch.status === 'recognizing');
        renderBatches(batches, total);
      } catch (err) {
        clear(batchesBody);
        renderBatchesState('无法读取批次', err.message, {
          label: '重试',
          onClick: () => loadBatches(),
        });
        if (batchesTotal) batchesTotal.textContent = '本地保存，重启服务后仍在';
      } finally {
        state.loadingBatches = false;
      }
    }

    /* ---- 事件 ---- */

    form.addEventListener('submit', (event) => {
      event.preventDefault();
      doUpload();
    });

    for (const radio of modeRadios) {
      radio.addEventListener('change', () => {
        if (!radio.checked) return;
        uploadModeTouched = true;
        selectedMode = radio.value;
        renderUploadModes();
        applyAutoRecognizeState();
      });
    }
    if (modeSettings) modeSettings.addEventListener('click', openModelSettings);

    dropzone.addEventListener('click', () => fileInput.click());
    dropzone.addEventListener('keydown', (event) => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        fileInput.click();
      }
    });
    fileInput.addEventListener('change', () => {
      if (fileInput.files && fileInput.files.length) addFiles(fileInput.files);
      fileInput.value = '';
    });

    ['dragenter', 'dragover'].forEach((type) => {
      dropzone.addEventListener(type, (event) => {
        event.preventDefault();
        event.stopPropagation();
        if (!state.uploading) dropzone.classList.add('is-dragover');
      });
    });
    ['dragleave', 'dragend', 'drop'].forEach((type) => {
      dropzone.addEventListener(type, (event) => {
        event.preventDefault();
        event.stopPropagation();
        dropzone.classList.remove('is-dragover');
      });
    });
    dropzone.addEventListener('drop', (event) => {
      const files = event.dataTransfer && event.dataTransfer.files;
      if (files && files.length) addFiles(files);
    });

    window.addEventListener('dragover', (event) => {
      if (event.dataTransfer && Array.from(event.dataTransfer.types || []).includes('Files')) {
        event.preventDefault();
      }
    });
    window.addEventListener('drop', (event) => {
      if (event.dataTransfer && event.dataTransfer.files && event.dataTransfer.files.length) {
        event.preventDefault();
      }
    });

    document.addEventListener('paste', (event) => {
      const clipboard = event.clipboardData;
      if (!clipboard) return;
      const files = [];
      if (clipboard.items) {
        for (const item of clipboard.items) {
          if (item.kind === 'file' && item.type.startsWith('image/')) {
            const file = item.getAsFile();
            if (file) files.push(file);
          }
        }
      }
      if (!files.length && clipboard.files) {
        for (const file of clipboard.files) {
          if (file.type.startsWith('image/')) files.push(file);
        }
      }
      if (!files.length) return;
      event.preventDefault();
      addFiles(files, { pasted: true });
    });

    byId('refresh-batches').addEventListener('click', () => loadBatches());

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) loadBatches({ quiet: true });
    });
    window.addEventListener('pageshow', (event) => {
      if (event.persisted) loadBatches({ quiet: true });
    });

    window.setInterval(() => {
      if (!document.hidden && state.hasRecognizing && !state.uploading) {
        loadBatches({ quiet: true });
      }
    }, 5000);

    window.addEventListener('beforeunload', (event) => {
      if (state.uploading) {
        event.preventDefault();
        event.returnValue = '';
      }
    });

    renderUploadModes();
    applyAutoRecognizeState();
    loadConfig();
    loadBatches();
  }

  /* =========================================================
   * 校对页
   * ========================================================= */

  const R = {
    batchId: null,
    config: null,
    configured: null,
    batch: null,
    pages: [],
    categories: [],
    summary: null,
    job: null,
    currentPageId: null,
    page: null,
    items: [],
    rawJson: null,
    bboxByRow: new Map(),
    bboxByIndex: [],
    filter: 'all',
    mode: null,
    modeTouched: false,
    reviewedAll: false,
    confirmed: false,
    variant: 'processed',
    imageNonce: 0,
    natW: 0,
    natH: 0,
    zoom: { scale: 1, x: 0, y: 0, fit: true, dragging: false },
    pollTimer: null,
    pollActive: false,
    polling: false,
    pendingSaves: 0,
    needsRegroup: false,
    needsTableRefresh: false,
    saveStates: new Map(),
    saveQueues: new Map(),
    itemsCreated: null,
    busy: false,
    pageVersion: 0,
    lastTabSignature: '',
    lastModeSignature: '',
    skippedNotifiedIds: null,
    refs: {},
    tip: null,
  };

  function initReview() {
    const r = R.refs;
    r.title = byId('batch-title');
    r.crumb = byId('batch-crumb');
    r.meta = byId('batch-meta');
    r.statusChip = byId('status-chip');
    r.recognizeAll = byId('recognize-all');
    r.exportGroup = byId('export-group');
    r.confirmTop = byId('confirm-top');
    r.progressLine = byId('progress-line');
    r.progressFill = byId('progress-fill');
    r.progressText = byId('progress-text');
    r.batchMode = byId('batch-mode');
    r.modeHint = byId('mode-hint');
    r.restructureAll = byId('restructure-all');
    r.restructureSkipBanner = byId('restructure-skip-banner');
    r.restructureSkipText = byId('restructure-skip-text');
    r.restructureSkipClose = byId('restructure-skip-close');
    r.workbench = byId('workbench');
    r.pageTabs = byId('page-tabs');
    r.variantSeg = byId('variant-seg');
    r.zoomIn = byId('zoom-in');
    r.zoomOut = byId('zoom-out');
    r.zoomLabel = byId('zoom-label');
    r.fitWidth = byId('fit-width');
    r.canvas = byId('canvas');
    r.canvasLoading = byId('canvas-loading');
    r.stage = byId('stage');
    r.image = byId('page-image');
    r.bboxLayer = byId('bbox-layer');
    r.canvasNote = byId('canvas-note');
    r.canvasNoteTitle = byId('canvas-note-title');
    r.canvasNoteText = byId('canvas-note-text');
    r.canvasNoteActions = byId('canvas-note-actions');
    r.canvasHint = byId('canvas-hint');
    r.canvasTip = byId('canvas-tip');
    r.orderToggle = byId('order-toggle');
    r.tablePane = byId('table-pane');
    r.filterChips = byId('filter-chips');
    r.pageState = byId('page-state');
    r.pageRecognize = byId('page-recognize');
    r.pageRestructure = byId('page-restructure');
    r.addRow = byId('add-row');
    r.tableScroll = byId('table-scroll');
    r.itemsTable = byId('items-table');
    r.itemsBody = byId('items-body');
    r.tableState = byId('table-state');
    r.rawBox = byId('raw-box');
    r.rawJson = byId('raw-json');
    r.verifyBar = byId('verify-bar');
    r.statRows = byId('stat-rows');
    r.statErrors = byId('stat-errors');
    r.statWarnings = byId('stat-warnings');
    r.statLow = byId('stat-low');
    r.verifyHint = byId('verify-hint');
    r.reviewedWrap = byId('reviewed-wrap');
    r.reviewedCheckbox = byId('reviewed-all');
    r.confirmedNote = byId('confirmed-note');
    r.confirmBtn = byId('confirm-btn');
    r.fatal = byId('review-fatal');
    r.fatalTitle = byId('fatal-title');
    r.fatalText = byId('fatal-text');
    r.categoryList = byId('category-list');

    setupModal();
    setupModelSettingsButton();
    bindReviewEvents();
    onConfigChange(() => {
      R.lastTabSignature = '';
      renderModeSelect();
      renderTabs();
      renderActions();
      renderStats();
      renderVerifyBar();
    });

    const match = window.location.pathname.match(/\/batches\/(\d+)/);
    R.batchId = document.body.dataset.batchId || (match ? match[1] : '');
    if (!R.batchId) {
      showFatal('找不到批次编号', '地址应为 /batches/{id}。');
      return;
    }
    document.body.dataset.batchId = String(R.batchId);
    bootReview();
  }

  async function bootReview() {
    const [configResult, batchResult] = await Promise.allSettled([
      api('/api/config'),
      api(`/api/batches/${R.batchId}`),
    ]);

    if (configResult.status === 'fulfilled') {
      R.config = configResult.value;
      setupConfigUI(R.config, null);
    } else {
      R.config = null;
      setupConfigUI(null, configResult.reason);
    }

    if (batchResult.status === 'rejected') {
      showFatal('无法打开批次', batchResult.reason && batchResult.reason.message);
      return;
    }

    applyBatchData(batchResult.value);
    if (!R.pages.length) {
      renderNoPages();
      return;
    }
    await selectPage(R.pages[0].id, { force: true });
    if (recognitionActive()) startPolling(400);
  }

  function showFatal(title, text) {
    if (!R.refs.fatal) return;
    R.refs.workbench.hidden = true;
    R.refs.verifyBar.hidden = true;
    R.refs.progressLine.hidden = true;
    R.refs.fatal.hidden = false;
    R.refs.fatalTitle.textContent = title || '无法打开批次';
    R.refs.fatalText.textContent = text || '请返回批次列表后重试。';
    stopPolling();
  }

  function currentPage() {
    if (!R.currentPageId) return R.page;
    return R.pages.find((page) => page.id === R.currentPageId) || R.page;
  }

  function currentPageStatus() {
    const page = currentPage();
    return page ? page.status : null;
  }

  function currentMode() {
    if (R.mode) return String(R.mode);
    if (R.batch && R.batch.extract_mode) return String(R.batch.extract_mode);
    return defaultExtractionMode();
  }

  function renderModeSelect() {
    const select = R.refs.batchMode;
    if (!select) return;
    const mode = currentMode();
    R.mode = mode;
    const modes = extractionModes();
    const modeSignature = [
      mode,
      R.confirmed ? '1' : '0',
      modeBlockReason(mode),
      modes.map((item) => `${item.id}:${item.label}:${modeAvailable(item.id) ? '1' : modeBlockReason(item.id)}`).join(','),
    ].join('|');
    if (modeSignature === R.lastModeSignature) return;
    R.lastModeSignature = modeSignature;
    clear(select);
    let found = false;
    for (const optionMode of modes) {
      const option = document.createElement('option');
      option.value = optionMode.id;
      option.disabled = !modeAvailable(optionMode.id);
      option.textContent = (optionMode.label || MODE_LABELS[optionMode.id] || optionMode.id) +
        (option.disabled ? '（不可用）' : '');
      if (option.disabled) option.title = modeBlockReason(optionMode.id);
      if (optionMode.id === mode) found = true;
      select.append(option);
    }
    if (!found) {
      const option = document.createElement('option');
      option.value = mode;
      option.disabled = !modeAvailable(mode);
      option.textContent = (MODE_LABELS[mode] || mode) + (option.disabled ? '（不可用）' : '');
      select.append(option);
    }
    select.value = mode;
    select.disabled = R.confirmed;
    const blocked = !modeAvailable(mode);
    select.classList.toggle('is-blocked', blocked);
    select.title = blocked
      ? (modeBlockReason(mode) || '该识别方式当前不可用')
      : '识别方式；视觉直读与双读需要支持视觉的模型';
    if (R.refs.modeHint) {
      R.refs.modeHint.hidden = !blocked;
      R.refs.modeHint.textContent = blocked ? modeHintLabel(mode) : '';
      R.refs.modeHint.title = blocked
        ? (modeBlockReason(mode) || '该识别方式当前不可用')
        : '';
    }
  }

  function itemById(id) {
    return R.items.find((item) => String(item.id) === String(id)) || null;
  }

  function findRow(id) {
    return R.refs.itemsBody.querySelector(`tr.item-row[data-id="${String(id)}"]`);
  }

  function applyBatchData(data, options = {}) {
    const fromPoll = Boolean(options.fromPoll);
    const wasConfirmed = R.confirmed;
    R.batch = (data && data.batch) || R.batch;
    R.pages = Array.isArray(data && data.pages) ? data.pages : [];
    R.categories = Array.isArray(data && data.categories) ? data.categories : [];
    if (!fromPoll || R.pendingSaves === 0) {
      R.summary = (data && data.summary) || R.summary || { rows: 0, errors: 0, warnings: 0, low_confidence: 0 };
    }
    R.job = (data && data.job) || null;
    observeSkippedPages(R.job);
    const batchMode = (R.batch && R.batch.extract_mode) || (data && data.extract_mode);
    if (batchMode && !R.modeTouched) {
      R.mode = String(batchMode);
    }
    if (!R.mode) R.mode = defaultExtractionMode();
    R.confirmed = Boolean(R.batch && R.batch.status === 'confirmed');
    if (R.confirmed && !wasConfirmed) {
      R.reviewedAll = true;
      R.refs.reviewedCheckbox.checked = true;
    }
    if (R.page && R.currentPageId) {
      const fresh = R.pages.find((page) => page.id === R.currentPageId);
      if (fresh) R.page = Object.assign({}, R.page, fresh);
    }
    renderHeader();
    renderModeSelect();
    renderTabs();
    renderProgress();
    renderStats();
    renderActions();
    renderVerifyBar();
    renderCategoryOptions();
    if (R.confirmed && !wasConfirmed) {
      stopPolling();
      renderTable();
    }
  }

  function renderHeader() {
    const batch = R.batch || {};
    const r = R.refs;
    r.title.textContent = batch.title || `批次 #${R.batchId}`;
    document.title = `${batch.title || '校对'} · Menu2DB`;
    r.crumb.textContent = `批次 #${batch.id != null ? batch.id : R.batchId}`;
    const meta = [];
    if (batch.provider || batch.model) {
      meta.push([batch.provider, batch.model].filter(Boolean).join(' / '));
    }
    meta.push(`${R.pages.length || batch.page_count || 0} 页`);
    if (batch.created_at) meta.push(formatDate(batch.created_at));
    r.meta.textContent = meta.join(' · ');
    const status = BATCH_STATUS[batch.status] || { label: batch.status || '未知', tone: 'pending' };
    setBadge(r.statusChip, status.label, status.tone);
    r.statusChip.hidden = false;
  }

  function renderTabs() {
    const r = R.refs;
    const signature = `${R.currentPageId}|${recognitionReady() ? '1' : '0'}|` +
      `${recognitionBlockReason()}|` +
      R.pages.map((page) => `${page.id}:${page.status}`).join('|');
    if (signature === R.lastTabSignature) return;
    R.lastTabSignature = signature;
    clear(r.pageTabs);

    if (!R.pages.length) {
      r.pageTabs.append(make('span', 'tabs-empty', '无页面'));
      return;
    }

    for (const page of R.pages) {
      const wrap = make('div', `page-tab${page.id === R.currentPageId ? ' is-active' : ''}`);
      wrap.dataset.pageId = String(page.id);
      const main = make('button', 'tab-main');
      main.type = 'button';
      main.setAttribute('role', 'tab');
      main.setAttribute('aria-selected', page.id === R.currentPageId ? 'true' : 'false');
      main.title = page.original_name || `第 ${page.idx} 页`;
      main.append(make('span', 'tab-label', `第 ${page.idx} 页`));
      const status = PAGE_STATUS[page.status] || { label: page.status || '未知', tone: 'pending' };
      main.append(make('span', `tab-state ${PAGE_STATE_CLASS[page.status] || 'state-pending'}`, status.label));
      main.addEventListener('click', () => selectPage(page.id));
      wrap.append(main);

      if ((page.status === 'failed' || page.status === 'pending') && !R.confirmed) {
        const retry = make('button', 'tab-retry', '重试');
        retry.type = 'button';
        retry.title = `重试第 ${page.idx} 页`;
        retry.disabled = !recognitionReady();
        if (retry.disabled) retry.title = recognitionBlockReason() || '识别服务未就绪';
        retry.addEventListener('click', (event) => {
          event.stopPropagation();
          selectPage(page.id);
          recognizePage(page.id);
        });
        wrap.append(retry);
      }
      r.pageTabs.append(wrap);
    }

    const active = r.pageTabs.querySelector('.page-tab.is-active');
    if (active) {
      const left = active.offsetLeft;
      const right = left + active.offsetWidth;
      const viewLeft = r.pageTabs.scrollLeft;
      const viewRight = viewLeft + r.pageTabs.clientWidth;
      if (left < viewLeft) r.pageTabs.scrollLeft = Math.max(0, left - 4);
      else if (right > viewRight) r.pageTabs.scrollLeft = right - r.pageTabs.clientWidth + 4;
    }
  }

  function renderProgress() {
    const r = R.refs;
    const active = recognitionActive();
    const job = R.job;
    const jobActive = job && !['done', 'finished', 'failed', 'error'].includes(String(job.status || '').toLowerCase());
    if (!active && !jobActive) {
      r.progressLine.hidden = true;
      return;
    }
    const total = Number(job && job.total) || R.pages.length || 0;
    const done = job && job.done != null
      ? Number(job.done)
      : R.pages.filter((page) => page.status === 'ok' || page.status === 'failed').length;
    const pct = total ? clamp(Math.round((done / total) * 100), 0, 100) : 0;
    r.progressFill.style.width = `${pct}%`;
    let label = `处理进度 ${done}/${total}`;
    if (job && job.running_page_id) {
      const running = R.pages.find((page) => page.id === job.running_page_id);
      if (running) label += ` · 第 ${running.idx} 页`;
    }
    if (job && job.errors && Number(job.errors) > 0) label += ` · ${job.errors} 个错误`;
    r.progressText.textContent = label;
    r.progressLine.hidden = false;
  }

  function renderActions() {
    const r = R.refs;
    const actionable = R.pages.some((page) => page.status === 'pending' || page.status === 'failed');
    const active = recognitionActive();
    let reason = '';
    if (!recognitionReady()) reason = recognitionBlockReason() || '识别服务未就绪';
    else if (R.confirmed) reason = '批次已入库';
    else if (active) reason = '识别进行中';
    else if (!actionable) reason = '所有页面均已识别';
    else if (R.busy) reason = '正在处理';
    r.recognizeAll.disabled = Boolean(reason);
    r.recognizeAll.title = reason || '识别所有待识别与失败的页面';
    r.recognizeAll.textContent = active ? '处理中…' : actionable ? '全部识别' : '全部已识别';

    const restructureReason = [];
    if (R.confirmed) restructureReason.push('批次已入库');
    else if (!restructureReady()) restructureReason.push(restructureBlockReason() || '结构化模型不可用');
    else if (!R.pages.length) restructureReason.push('没有可处理的页面');
    else if (active) restructureReason.push('任务进行中');
    else if (R.busy) restructureReason.push('正在处理');
    if (r.restructureAll) {
      r.restructureAll.disabled = restructureReason.length > 0;
      r.restructureAll.title = restructureReason.length
        ? restructureReason.join('；')
        : '只重跑文本结构化，不重新 OCR；换模型后使用';
    }

    renderExportGroup();
    renderPageState();
    updateConfirmButtons();
  }

  function renderExportGroup() {
    const group = R.refs.exportGroup;
    clear(group);
    if (R.confirmed) {
      group.append(make('span', 'export-label', '导出'));
      for (const format of ['csv', 'json', 'xlsx']) {
        const button = make('button', 'btn btn-ghost btn-sm export-btn', format.toUpperCase());
        button.type = 'button';
        button.title = `导出 ${format.toUpperCase()}`;
        button.addEventListener('click', () => exportBatch(format));
        group.append(button);
      }
    } else {
      const button = make('button', 'btn btn-ghost btn-sm export-btn', '导出');
      button.type = 'button';
      button.disabled = true;
      button.title = '确认入库后可导出 CSV / JSON / XLSX';
      group.append(button);
    }
  }

  function renderPageState() {
    const r = R.refs;
    const page = currentPage();
    if (!page) {
      r.pageState.textContent = R.pages.length ? '载入中…' : '无页面';
      r.pageRecognize.hidden = true;
      if (r.pageRestructure) r.pageRestructure.hidden = true;
      r.addRow.hidden = R.confirmed || !R.pages.length;
      return;
    }
    const status = PAGE_STATUS[page.status] || { label: page.status || '未知', tone: 'pending' };
    r.pageState.textContent = `第 ${page.idx} 页 · ${status.label} · ${R.items.length} 行`;
    const canAct = (page.status === 'failed' || page.status === 'pending') && !R.confirmed;
    r.pageRecognize.hidden = !canAct;
    if (canAct) {
      r.pageRecognize.textContent = page.status === 'failed' ? '重试本页' : '识别本页';
      r.pageRecognize.disabled = !recognitionReady() || R.busy || recognitionActive();
      r.pageRecognize.title = !recognitionReady()
        ? (recognitionBlockReason() || '识别服务未就绪')
        : recognitionActive() ? '识别进行中' : '识别这一页';
    }
    if (r.pageRestructure) {
      const pageRestructureReason = [];
      if (R.confirmed) pageRestructureReason.push('批次已入库');
      else if (!restructureReady()) pageRestructureReason.push(restructureBlockReason() || '结构化模型不可用');
      else if (recognitionActive()) pageRestructureReason.push('任务进行中');
      else if (R.busy) pageRestructureReason.push('正在处理');
      r.pageRestructure.hidden = R.confirmed;
      r.pageRestructure.disabled = pageRestructureReason.length > 0;
      r.pageRestructure.title = pageRestructureReason.length
        ? pageRestructureReason.join('；')
        : '只重跑本页文本结构化，不重新 OCR';
    }
    r.addRow.hidden = R.confirmed;
    r.addRow.disabled = R.confirmed || R.busy;
  }

  function setStat(el, value, zero) {
    if (!el) return;
    el.textContent = String(value == null ? 0 : value);
    if (el.parentElement) el.parentElement.classList.toggle('is-zero', Boolean(zero));
  }

  function renderStats() {
    const summary = R.summary || { rows: 0, errors: 0, warnings: 0, low_confidence: 0 };
    const rows = Number(summary.rows) || 0;
    const errors = Number(summary.errors) || 0;
    const warnings = Number(summary.warnings) || 0;
    const low = Number(summary.low_confidence) || 0;
    setStat(R.refs.statRows, rows, rows === 0);
    setStat(R.refs.statErrors, errors, errors === 0);
    setStat(R.refs.statWarnings, warnings, warnings === 0);
    setStat(R.refs.statLow, low, low === 0);
    renderFilterCounts();
    updateConfirmButtons();
  }

  function renderFilterCounts() {
    const counts = { all: R.items.length, needs: 0, error: 0, low: 0 };
    for (const item of R.items) {
      const level = itemMaxLevel(item);
      if (level === 'error' || level === 'warn') counts.needs += 1;
      if (itemHasError(item)) counts.error += 1;
      if (isLowConfidence(item)) counts.low += 1;
    }
    const chips = R.refs.filterChips;
    for (const key of Object.keys(counts)) {
      const el = chips.querySelector(`[data-count="${key}"]`);
      if (el) el.textContent = String(counts[key]);
    }
    for (const button of chips.querySelectorAll('.chip-filter')) {
      button.classList.toggle('is-active', button.dataset.filter === R.filter);
    }
  }

  function updateConfirmButtons() {
    const r = R.refs;
    const summary = R.summary || { rows: 0, errors: 0, warnings: 0, low_confidence: 0 };
    const errors = Number(summary.errors) || 0;
    const rows = Number(summary.rows) || 0;
    const reasons = [];
    if (R.confirmed) reasons.push('已入库');
    else {
      if (errors > 0) reasons.push(`还有 ${errors} 个错误行`);
      if (rows === 0) reasons.push('没有可入库的行');
      if (recognitionActive()) reasons.push('识别进行中');
      if (!R.reviewedAll) reasons.push('请先勾选已核对');
      if (R.busy) reasons.push('正在处理');
    }
    const disabled = reasons.length > 0;
    for (const button of [r.confirmBtn, r.confirmTop]) {
      if (!button) continue;
      button.disabled = disabled;
      button.title = reasons.join('；') || '确认后写入正式数据表';
    }
    r.reviewedCheckbox.disabled = R.confirmed;
    r.verifyHint.className = 'verify-hint' + (errors > 0 ? ' is-error' : '');
    if (R.confirmed) r.verifyHint.textContent = '';
    else if (errors > 0) r.verifyHint.textContent = `还有 ${errors} 个错误行需要修正`;
    else if (rows === 0) r.verifyHint.textContent = '尚无已识别的行';
    else if (recognitionActive()) r.verifyHint.textContent = '识别完成后可确认';
    else if (!R.reviewedAll) r.verifyHint.textContent = '勾选已核对后可入库';
    else r.verifyHint.textContent = '可以确认入库';
  }

  function renderVerifyBar() {
    const r = R.refs;
    r.verifyBar.classList.toggle('is-confirmed', R.confirmed);
    r.reviewedWrap.hidden = R.confirmed;
    r.confirmBtn.hidden = R.confirmed;
    r.confirmTop.hidden = R.confirmed;
    r.confirmedNote.hidden = !R.confirmed;
    if (R.confirmed) {
      r.confirmedNote.textContent = R.itemsCreated != null ? `已入库 ${R.itemsCreated} 行` : '已入库 · 只读';
    }
    updateConfirmButtons();
  }

  function renderCategoryOptions() {
    const list = R.refs.categoryList;
    if (!list) return;
    const names = new Set();
    for (const category of R.categories) if (category.name) names.add(category.name);
    for (const item of R.items) if (item.category_name) names.add(item.category_name);
    clear(list);
    for (const name of Array.from(names).sort((a, b) => a.localeCompare(b, 'zh'))) {
      const option = document.createElement('option');
      option.value = name;
      list.append(option);
    }
  }

  function renderRaw() {
    const pre = R.refs.rawJson;
    if (!pre) return;
    if (R.rawJson) {
      try {
        pre.textContent = JSON.stringify(R.rawJson, null, 2);
      } catch (err) {
        pre.textContent = '无法序列化模型原始输出。';
      }
    } else if (R.page && R.page.status === 'failed') {
      pre.textContent = '识别失败，无结构化结果。';
    } else {
      pre.textContent = '尚无识别结果。';
    }
  }

  /* ---- 页面加载 ---- */

  async function selectPage(pageId, options = {}) {
    const id = Number(pageId);
    if (!options.force && id === R.currentPageId && R.page) return;
    if (R.pendingSaves > 0) await waitForSaves();
    clearBbox();
    await loadPage(id);
  }

  async function loadPage(pageId) {
    const token = ++R.pageVersion;
    R.currentPageId = Number(pageId);
    R.page = null;
    R.items = [];
    R.rawJson = null;
    R.bboxByRow = new Map();
    R.bboxByIndex = [];
    R.saveStates.clear();
    R.saveQueues.clear();
    R.pendingSaves = 0;
    R.needsRegroup = false;
    R.needsTableRefresh = false;
    R.lastTabSignature = '';
    renderTabs();
    if (R.refs.pageState) R.refs.pageState.textContent = '载入中…';
    renderTable();
    renderRaw();
    hideCanvasNote();
    clearBbox();
    setCanvasLoading(true);
    R.refs.stage.hidden = true;
    R.refs.canvasHint.hidden = true;

    try {
      const data = await api(`/api/pages/${pageId}`);
      if (token !== R.pageVersion) return;
      R.page = data.page;
      R.items = Array.isArray(data.items) ? data.items : [];
      R.rawJson = data.raw_json || null;
      R.variant = 'processed';
      R.zoom.fit = true;
      R.bboxByRow = new Map();
      R.bboxByIndex = [];
      ((R.rawJson && R.rawJson.rows) || []).forEach((row, index) => {
        if (!row) return;
        R.bboxByIndex[index] = row.bbox || null;
        if (row.bbox && row.row_index != null) R.bboxByRow.set(row.row_index, row.bbox);
      });
      const index = R.pages.findIndex((page) => page.id === data.page.id);
      if (index >= 0) R.pages[index] = Object.assign({}, R.pages[index], data.page);
      R.lastTabSignature = '';
      renderTabs();
      renderVariantButtons();
      renderTable();
      renderRaw();
      renderCategoryOptions();
      renderPageState();
      loadImage();
    } catch (err) {
      if (token !== R.pageVersion) return;
      setCanvasLoading(false);
      R.refs.stage.hidden = true;
      renderTableStateMessage('无法加载页面', err.message, [
        { label: '重试', onClick: () => loadPage(pageId) },
      ]);
      renderPageState();
      showCanvasNote('无法加载页面', err.message, [
        { label: '重试', onClick: () => loadPage(pageId) },
      ]);
      toast(err.message || '加载页面失败', 'error');
    }
  }

  function renderNoPages() {
    R.refs.canvasHint.hidden = false;
    R.refs.canvasHint.textContent = '该批次没有页面';
    R.refs.itemsTable.hidden = true;
    clear(R.refs.itemsBody);
    renderTableStateMessage(
      '该批次没有页面',
      '上传文件中没有可识别的图片或 PDF 页面。',
      [{ label: '返回上传', href: '/' }]
    );
    renderPageState();
  }

  /* ---- 图片 ---- */

  function renderVariantButtons() {
    for (const button of R.refs.variantSeg.querySelectorAll('[data-variant]')) {
      button.classList.toggle('is-active', button.dataset.variant === R.variant);
    }
  }

  function setCanvasLoading(show) {
    if (R.refs.canvasLoading) R.refs.canvasLoading.hidden = !show;
  }

  function hideCanvasNote() {
    if (R.refs.canvasNote) R.refs.canvasNote.hidden = true;
  }

  function showCanvasNote(title, text, actions) {
    const r = R.refs;
    r.canvasNoteTitle.textContent = title || '';
    r.canvasNoteText.textContent = text || '';
    clear(r.canvasNoteActions);
    for (const action of actions || []) {
      const button = make(
        'button',
        `btn ${action.kind === 'ghost' ? 'btn-ghost' : 'btn-secondary'} btn-sm`,
        action.label
      );
      button.type = 'button';
      button.disabled = Boolean(action.disabled);
      if (action.title) button.title = action.title;
      button.addEventListener('click', action.onClick);
      r.canvasNoteActions.append(button);
    }
    r.canvasNote.hidden = false;
  }

  function showPageNote() {
    const page = R.page;
    if (!page) return;
    if (page.status === 'failed') {
      showCanvasNote('本页识别失败', page.error || '模型未返回可校验的结果。', [
        {
          label: '重试识别',
          onClick: () => recognizePage(page.id),
          disabled: !recognitionReady() || R.confirmed || R.busy,
          title: !recognitionReady() ? (recognitionBlockReason() || '识别服务未就绪') : '',
        },
        { label: '隐藏提示，查看原图', kind: 'ghost', onClick: hideCanvasNote },
      ]);
    } else if (page.status === 'running') {
      showCanvasNote('正在识别本页', '识别完成后表格会自动刷新。', []);
    } else if (page.status === 'pending') {
      showCanvasNote('该页尚未识别', '点击按钮开始识别，或使用右上角的「全部识别」。', [
        {
          label: '识别本页',
          onClick: () => recognizePage(page.id),
          disabled: !recognitionReady() || R.confirmed || R.busy,
          title: !recognitionReady() ? (recognitionBlockReason() || '识别服务未就绪') : '',
        },
      ]);
    }
  }

  function loadImage() {
    if (!R.page) return;
    const page = R.page;
    if (page.status === 'failed' || page.status === 'pending' || page.status === 'running') {
      showPageNote();
    } else {
      hideCanvasNote();
    }
    requestImage();
  }

  function requestImage() {
    const r = R.refs;
    if (!R.page) return;
    setCanvasLoading(true);
    r.stage.hidden = true;
    r.canvasHint.hidden = true;
    clearBbox();
    const variant = R.variant;
    const url = `/api/pages/${R.page.id}/image?variant=${encodeURIComponent(variant)}` +
      `&max_w=1600&_=${++R.imageNonce}`;
    r.image.alt = `第 ${R.page.idx} 页${variant === 'processed' ? '处理图' : '原图'}`;

    r.image.onload = () => {
      R.natW = r.image.naturalWidth || 0;
      R.natH = r.image.naturalHeight || 0;
      if (!R.natW || !R.natH) {
        handleImageError();
        return;
      }
      r.stage.style.width = `${R.natW}px`;
      r.stage.style.height = `${R.natH}px`;
      r.stage.hidden = false;
      setCanvasLoading(false);
      r.canvasHint.hidden = true;
      window.requestAnimationFrame(() => {
        if (R.zoom.fit) fitWidth();
        else { clampPan(); applyTransform(); }
      });
      if (R.page && (R.page.status === 'failed' || R.page.status === 'pending' || R.page.status === 'running')) {
        showPageNote();
      }
    };

    r.image.onerror = () => {
      if (R.variant === 'processed') {
        R.variant = 'original';
        renderVariantButtons();
        requestImage();
        return;
      }
      handleImageError();
    };

    r.image.src = url;
  }

  function handleImageError() {
    setCanvasLoading(false);
    R.refs.stage.hidden = true;
    const actions = [{ label: '重新加载图片', onClick: () => requestImage() }];
    if (R.page && R.page.status === 'failed') {
      actions.unshift({
        label: '重试识别',
        onClick: () => recognizePage(R.page.id),
        disabled: !recognitionReady() || R.confirmed,
      });
    }
    showCanvasNote('无法加载页面图片', '图片可能尚未生成或已被清理。可以重新加载，或重试识别。', actions);
  }

  function canvasSize() {
    const rect = R.refs.canvas.getBoundingClientRect();
    return { width: rect.width, height: rect.height };
  }

  function applyTransform() {
    const zoom = R.zoom;
    R.refs.stage.style.transform =
      `translate3d(${zoom.x}px, ${zoom.y}px, 0) scale(${zoom.scale})`;
    R.refs.zoomLabel.textContent = `${Math.round(zoom.scale * 100)}%`;
  }

  function clampPan() {
    if (!R.natW) return;
    const { width, height } = canvasSize();
    const imageW = R.natW * R.zoom.scale;
    const imageH = R.natH * R.zoom.scale;
    const visible = 48;
    R.zoom.x = clamp(R.zoom.x, -imageW + visible, width - visible);
    R.zoom.y = clamp(R.zoom.y, -imageH + visible, height - visible);
  }

  function fitWidth() {
    if (!R.natW) return;
    const { width, height } = canvasSize();
    if (!width || !height) return;
    const pad = 16;
    const scale = clamp((width - pad * 2) / R.natW, 0.05, 3);
    R.zoom.scale = scale;
    R.zoom.x = (width - R.natW * scale) / 2;
    R.zoom.y = R.natH * scale > height - pad * 2 ? pad : (height - R.natH * scale) / 2;
    R.zoom.fit = true;
    applyTransform();
  }

  function setZoom(next, originX, originY) {
    if (!R.natW) return;
    const { width, height } = canvasSize();
    const ox = originX == null ? width / 2 : originX;
    const oy = originY == null ? height / 2 : originY;
    const previous = R.zoom.scale || 1;
    const scale = clamp(next, 0.5, 3);
    if (Math.abs(scale - previous) < 0.0005) return;
    R.zoom.x = ox - (ox - R.zoom.x) * (scale / previous);
    R.zoom.y = oy - (oy - R.zoom.y) * (scale / previous);
    R.zoom.scale = scale;
    R.zoom.fit = false;
    clampPan();
    applyTransform();
  }

  function centerAt(scale) {
    if (!R.natW) return;
    const { width, height } = canvasSize();
    R.zoom.scale = scale;
    R.zoom.x = (width - R.natW * scale) / 2;
    R.zoom.y = (height - R.natH * scale) / 2;
    R.zoom.fit = false;
    clampPan();
    applyTransform();
  }

  function clearBbox() {
    clear(R.refs.bboxLayer);
  }

  function highlightBbox(item) {
    clearBbox();
    if (!item || (!R.bboxByRow.size && !R.bboxByIndex.length)) return;
    const source = Number(item.source_row_index);
    let bbox = null;
    if (Number.isFinite(source)) {
      if (R.bboxByRow.has(source)) bbox = R.bboxByRow.get(source);
      else if (source > 0 && R.bboxByIndex[source - 1]) bbox = R.bboxByIndex[source - 1];
    }
    if (!bbox) return;
    const x = clamp(Number(bbox.x) || 0, 0, 1);
    const y = clamp(Number(bbox.y) || 0, 0, 1);
    const w = clamp(Number(bbox.w) || 0, 0, 1 - x);
    const h = clamp(Number(bbox.h) || 0, 0, 1 - y);
    if (!w || !h) return;
    const box = make('div', 'bbox');
    box.style.left = `${x * 100}%`;
    box.style.top = `${y * 100}%`;
    box.style.width = `${w * 100}%`;
    box.style.height = `${h * 100}%`;
    R.refs.bboxLayer.append(box);
  }

  /* ---- 表格渲染 ---- */

  function itemLevelNeedsCheck(item) {
    const level = itemMaxLevel(item);
    return level === 'error' || level === 'warn';
  }

  function visibleItems() {
    return R.items.filter((item) => {
      if (R.filter === 'needs') return itemLevelNeedsCheck(item);
      if (R.filter === 'error') return itemHasError(item);
      if (R.filter === 'low') return isLowConfidence(item);
      return true;
    });
  }

  function categoryOrderMap() {
    const map = new Map();
    R.categories
      .slice()
      .sort((a, b) => (Number(a.sort_order) || 0) - (Number(b.sort_order) || 0) ||
        String(a.name || '').localeCompare(String(b.name || ''), 'zh'))
      .forEach((category, index) => {
        if (category.name) map.set(category.name, index);
      });
    return map;
  }

  function groupItems(items) {
    const order = categoryOrderMap();
    const sorted = items.slice().sort((a, b) =>
      (Number(a.order) || 0) - (Number(b.order) || 0) ||
      (Number(a.id) || 0) - (Number(b.id) || 0));
    const groups = new Map();
    for (const item of sorted) {
      const key = item.category_name || '';
      if (!groups.has(key)) groups.set(key, []);
      groups.get(key).push(item);
    }
    return Array.from(groups.entries()).sort(([a], [b]) => {
      const orderA = order.has(a) ? order.get(a) : (a ? 500000 : 999999);
      const orderB = order.has(b) ? order.get(b) : (b ? 500000 : 999999);
      return orderA - orderB || a.localeCompare(b, 'zh');
    });
  }

  function renderTable() {
    const r = R.refs;
    const scrollTop = r.tableScroll.scrollTop;
    const scrollLeft = r.tableScroll.scrollLeft;
    const visible = visibleItems();
    clear(r.itemsBody);

    for (const [group, items] of groupItems(visible)) {
      const groupRow = make('tr', 'group-row');
      const td = make('td');
      td.colSpan = 10;
      td.append(make('span', 'group-name', group || '未分类'));
      td.append(make('span', 'group-count', `${items.length} 行`));
      groupRow.append(td);
      r.itemsBody.append(groupRow);
      for (const item of items) r.itemsBody.append(buildItemRow(item));
    }

    r.itemsTable.hidden = visible.length === 0;
    renderTableState(visible.length);
    renderFilterCounts();
    r.tableScroll.scrollTop = scrollTop;
    r.tableScroll.scrollLeft = scrollLeft;
    R.needsRegroup = false;
    R.needsTableRefresh = false;
  }

  function renderTableState(visibleCount) {
    const r = R.refs;
    if (visibleCount > 0) {
      r.tableState.hidden = true;
      return;
    }
    if (R.items.length > 0) {
      renderTableStateMessage('没有符合筛选条件的行', '换个筛选条件，或查看全部行。', [
        { label: '查看全部', onClick: () => setFilter('all') },
      ]);
      return;
    }
    const page = R.page;
    if (!page) {
      renderTableStateMessage('载入中…', '正在读取本页识别结果。', []);
      return;
    }
    if (page.status === 'pending') {
      renderTableStateMessage('该页尚未识别', '先识别这一页，结果会出现在这里。', [
        {
          label: '识别本页',
          onClick: () => recognizePage(page.id),
          disabled: !recognitionReady() || R.confirmed,
        },
      ]);
    } else if (page.status === 'failed') {
      renderTableStateMessage('该页识别失败', page.error || '可重试识别，或直接手动添加行。', [
        {
          label: '重试识别',
          onClick: () => recognizePage(page.id),
          disabled: !recognitionReady() || R.confirmed,
        },
        { label: '添加一行', onClick: addRow, disabled: R.confirmed },
      ]);
    } else if (page.status === 'running') {
      renderTableStateMessage('正在识别…', '识别完成后表格会自动刷新。', []);
    } else {
      renderTableStateMessage(
        '该页可能不是价目表',
        '模型没有提取到任何行。请对照原图确认；若图中确有内容，可以手动添加一行。',
        [{ label: '添加一行', onClick: addRow, disabled: R.confirmed }]
      );
    }
  }

  function renderTableStateMessage(title, text, actions) {
    const r = R.refs;
    r.itemsTable.hidden = true;
    r.tableState.hidden = false;
    clear(r.tableState);
    r.tableState.append(make('p', 'table-state-title', title));
    if (text) r.tableState.append(make('p', 'table-state-text', text));
    for (const action of actions || []) {
      const button = make('button', 'btn btn-secondary btn-sm', action.label);
      button.type = 'button';
      button.disabled = Boolean(action.disabled);
      if (action.onClick) button.addEventListener('click', action.onClick);
      if (action.href) {
        const link = make('a', 'btn btn-secondary btn-sm', action.label);
        link.href = action.href;
        r.tableState.append(link);
        continue;
      }
      r.tableState.append(button);
    }
  }

  function buildItemRow(item) {
    const tr = make('tr', `item-row${R.confirmed ? ' is-readonly' : ''}`);
    tr.dataset.id = String(item.id);
    tr.dataset.group = item.category_name || '';
    const level = itemMaxLevel(item);
    if (level === 'error') tr.classList.add('has-error');
    else if (level === 'warn') tr.classList.add('has-warn');
    tr.append(
      buildCategoryCell(item),
      buildNameCell(item),
      buildTextCell(item, 'spec', '规格'),
      buildPriceTextCell(item),
      buildParsedCell(item),
      buildKindCell(item),
      buildTextCell(item, 'unit', '单位', 'unit-list'),
      buildConfidenceCell(item),
      buildWarningsCell(item),
      buildActionsCell(item)
    );
    return tr;
  }

  function makeCellInput(item, field, label, listId) {
    const input = make('input', 'cell-input');
    input.type = 'text';
    input.value = item[field] == null ? '' : String(item[field]);
    input.dataset.field = field;
    input.setAttribute('aria-label', label);
    input.autocomplete = 'off';
    input.spellcheck = false;
    if (listId) input.setAttribute('list', listId);
    const placeholders = {
      name: '名称',
      spec: '—',
      unit: '—',
      price_text: '38 / 38起 / 时价',
      category_name: '未分类',
    };
    if (placeholders[field]) input.placeholder = placeholders[field];
    if (field === 'price_text') input.classList.add('is-mono');
    input.addEventListener('keydown', onCellKeydown);
    input.addEventListener('blur', () => commitField(item, field, input));
    return input;
  }

  function onCellKeydown(event) {
    const input = event.currentTarget;
    if (event.key === 'Enter') {
      event.preventDefault();
      input.blur();
    } else if (event.key === 'Escape') {
      const tr = input.closest('tr.item-row');
      const item = tr ? itemById(tr.dataset.id) : null;
      if (item) input.value = item[input.dataset.field] == null ? '' : String(item[input.dataset.field]);
      input.blur();
    }
  }

  function buildCategoryCell(item) {
    const td = make('td', 'cell-category');
    if (R.confirmed) {
      td.append(make('span', 'cell-text', item.category_name || '未分类'));
      return td;
    }
    td.append(makeCellInput(item, 'category_name', '分类', 'category-list'));
    return td;
  }

  function buildNameCell(item) {
    const td = make('td', 'cell-name');
    const wrap = make('div', 'cell-name-wrap');
    if (R.confirmed) {
      wrap.append(make('span', 'cell-text', item.name || '—'));
    } else {
      wrap.append(makeCellInput(item, 'name', '名称'));
    }
    if (item.description) {
      const note = make('div', 'cell-note', item.description);
      note.title = item.description;
      wrap.append(note);
    }
    td.append(wrap);
    if (item.name) td.title = item.name;
    return td;
  }

  function buildTextCell(item, field, label, listId) {
    const td = make('td', `cell-${field}`);
    if (R.confirmed) {
      td.append(make('span', 'cell-text', item[field] || '—'));
      return td;
    }
    td.append(makeCellInput(item, field, label, listId));
    return td;
  }

  function buildPriceTextCell(item) {
    const td = make('td', 'cell-price-text');
    if (R.confirmed) {
      td.append(make('span', 'cell-text is-mono', item.price_text || '—'));
      return td;
    }
    td.append(makeCellInput(item, 'price_text', '价格原文'));
    return td;
  }

  function parsedNode(item) {
    const info = priceInfo(item);
    const span = make('span', `price-cell ${info.cls || ''}`.trim(), info.text);
    span.title = `原文：${item.price_text || '—'} · 类型：${KIND_LABELS[item.price_kind] || '未识别'}`;
    return span;
  }

  function buildParsedCell(item) {
    const td = make('td', 'cell-parsed');
    td.append(parsedNode(item));
    return td;
  }

  function buildKindCell(item) {
    const td = make('td', 'cell-kind');
    if (R.confirmed) {
      td.append(make('span', 'cell-text', KIND_LABELS[item.price_kind] || '未识别'));
      return td;
    }
    const select = make('select', 'cell-select');
    select.dataset.field = 'price_kind';
    select.setAttribute('aria-label', '价格类型');
    for (const [value, label] of KIND_OPTIONS) {
      const option = document.createElement('option');
      option.value = value;
      option.textContent = label;
      select.append(option);
    }
    select.value = KIND_LABELS[item.price_kind] ? item.price_kind : 'unknown';
    select.addEventListener('change', () => commitSelect(item, 'price_kind', select));
    td.append(select);
    return td;
  }

  function confidenceNode(item) {
    const value = item.confidence == null ? null : Number(item.confidence);
    const has = value != null && Number.isFinite(value);
    const wrap = make('div', `conf-cell${has ? '' : ' is-missing'}`);
    if (!has) {
      wrap.textContent = '—';
      return wrap;
    }
    const pct = Math.round(value * 100);
    const level = confidenceLevel(value);
    wrap.append(make('span', `conf-dot is-${level}`));
    wrap.append(document.createTextNode(`${pct}%`));
    wrap.title = `模型置信度 ${pct}%`;
    return wrap;
  }

  function buildConfidenceCell(item) {
    const td = make('td', 'cell-confidence');
    td.append(confidenceNode(item));
    return td;
  }

  function warningsNode(item) {
    const warnings = warningsOf(item)
      .slice()
      .sort((a, b) => warningRank(warningLevel(a)) - warningRank(warningLevel(b)));
    if (!warnings.length) return make('span', 'warn-none', '—');
    const wrap = make('div', 'warn-cell');
    for (const warning of warnings.slice(0, 2)) {
      const level = warningLevel(warning);
      const chip = make('span', `warn-chip lvl-${level}`, warningLabel(warning));
      const message = warning.message || `${warningLabel(warning)}（${warning.code || 'warning'}）`;
      chip.dataset.tip = message;
      chip.setAttribute('aria-label', message);
      wrap.append(chip);
    }
    if (warnings.length > 2) {
      const more = make('span', 'warn-more', `+${warnings.length - 2}`);
      more.dataset.tip = warnings
        .map((warning) => `${warningLabel(warning)}：${warning.message || ''}`)
        .join('\n');
      wrap.append(more);
    }
    return wrap;
  }

  function buildWarningsCell(item) {
    const td = make('td', 'cell-warnings');
    td.append(warningsNode(item));
    return td;
  }

  function buildActionsCell(item) {
    const td = make('td', 'cell-delete');
    if (R.confirmed) return td;
    const wrap = make('div', 'row-actions');
    wrap.append(make('span', 'row-flag'));
    const remove = make('button', 'row-del');
    remove.type = 'button';
    remove.title = '删除该行';
    remove.setAttribute('aria-label', '删除该行');
    const template = byId('tpl-trash');
    if (template && template.content && template.content.firstElementChild) {
      remove.append(template.content.firstElementChild.cloneNode(true));
    } else {
      remove.textContent = '×';
    }
    remove.addEventListener('click', () => confirmDeleteItem(item));
    wrap.append(remove);
    td.append(wrap);
    return td;
  }

  /* ---- 行内编辑 ---- */

  function rowSaveState(id) {
    const key = String(id);
    let state = R.saveStates.get(key);
    if (!state) {
      state = { pending: 0, error: false, dirty: new Set(), versions: {} };
      R.saveStates.set(key, state);
    }
    return state;
  }

  function setRowSaveStatus(id, status, message) {
    const tr = findRow(id);
    if (!tr) return;
    const flag = tr.querySelector('.row-flag');
    if (!flag) return;
    flag.className = `row-flag${status ? ` is-${status}` : ''}`;
    flag.textContent = status === 'error' ? '!' : status === 'saved' ? '✓' : '';
    flag.title = status === 'error'
      ? (message || '保存失败')
      : status === 'saving' ? '保存中…'
        : status === 'saved' ? '已保存' : '';
  }

  function commitField(item, field, input) {
    if (R.confirmed) {
      input.value = item[field] == null ? '' : String(item[field]);
      return;
    }
    let value = input.value.trim();
    if (field === 'category_name') value = value || null;
    applyFieldChange(item, field, value, input);
  }

  function commitSelect(item, field, select) {
    if (R.confirmed) return;
    applyFieldChange(item, field, select.value, select);
  }

  function applyFieldChange(item, field, value, control) {
    const previous = item[field] == null ? '' : item[field];
    const next = value == null ? '' : value;
    if (String(previous) === String(next)) {
      if (control) control.value = value == null ? '' : String(value);
      return;
    }

    item[field] = value;
    const key = String(item.id);
    const state = rowSaveState(key);
    state.dirty.add(field);
    state.error = false;
    state.versions[field] = (state.versions[field] || 0) + 1;
    const version = state.versions[field];
    state.pending += 1;
    R.pendingSaves += 1;
    setRowSaveStatus(item.id, 'saving');

    const payload = {};
    payload[field] = value;

    const task = (R.saveQueues.get(key) || Promise.resolve()).then(async () => {
      try {
        const response = await api(`/api/draft-items/${item.id}`, {
          method: 'PATCH',
          body: payload,
        });
        const serverItem = (response && response.item) || item;
        const oldGroup = item.category_name;
        const merged = Object.assign({}, serverItem);
        for (const dirtyField of state.dirty) {
          if (dirtyField !== field) merged[dirtyField] = item[dirtyField];
        }
        if (state.versions[field] !== version) merged[field] = item[field];
        Object.assign(item, merged);
        if (state.versions[field] === version) state.dirty.delete(field);
        if (response && response.summary) R.summary = response.summary;
        if (oldGroup !== item.category_name) R.needsRegroup = true;
        if (R.filter !== 'all') R.needsTableRefresh = true;
        updateItemInList(item);
        refreshRow(item);
        renderStats();
        renderPageState();
        maybeRefreshTable();
      } catch (err) {
        if (state.versions[field] === version) {
          item[field] = previous === '' ? (field === 'category_name' ? null : '') : previous;
          state.dirty.delete(field);
          if (control && document.activeElement !== control) {
            control.value = item[field] == null ? '' : String(item[field]);
          }
          refreshRow(item);
        }
        state.error = true;
        setRowSaveStatus(item.id, 'error', err.message);
        toast(err.message || '保存失败', 'error', 6000);
      } finally {
        state.pending = Math.max(0, state.pending - 1);
        R.pendingSaves = Math.max(0, R.pendingSaves - 1);
        if (state.pending === 0) {
          if (state.error) {
            setRowSaveStatus(item.id, 'error');
          } else {
            setRowSaveStatus(item.id, 'saved');
            window.setTimeout(() => {
              const current = R.saveStates.get(key);
              if (current && current.pending === 0 && !current.error) {
                setRowSaveStatus(item.id, '');
              }
            }, 1600);
          }
        }
        maybeRefreshTable();
      }
    });
    R.saveQueues.set(key, task);
  }

  function updateItemInList(item) {
    const index = R.items.findIndex((entry) => String(entry.id) === String(item.id));
    if (index >= 0) R.items[index] = item;
  }

  function refreshRow(item) {
    const tr = findRow(item.id);
    if (!tr) return;
    const level = itemMaxLevel(item);
    tr.classList.toggle('has-error', level === 'error');
    tr.classList.toggle('has-warn', level === 'warn');
    tr.dataset.group = item.category_name || '';
    const state = rowSaveState(item.id);
    for (const control of tr.querySelectorAll('[data-field]')) {
      const field = control.dataset.field;
      if (control === document.activeElement) continue;
      if (state.dirty.has(field)) continue;
      const next = item[field] == null ? '' : String(item[field]);
      if (control.value !== next) control.value = next;
    }
    const parsed = tr.querySelector('td.cell-parsed');
    if (parsed) {
      clear(parsed);
      parsed.append(parsedNode(item));
    }
    const confidence = tr.querySelector('td.cell-confidence');
    if (confidence) {
      clear(confidence);
      confidence.append(confidenceNode(item));
    }
    const warnings = tr.querySelector('td.cell-warnings');
    if (warnings) {
      clear(warnings);
      warnings.append(warningsNode(item));
    }
  }

  function maybeRefreshTable() {
    if (!(R.needsRegroup || R.needsTableRefresh)) return;
    if (R.pendingSaves > 0) return;
    const active = document.activeElement;
    if (active && R.refs.tablePane.contains(active)) return;
    renderTable();
  }

  function hasUnsavedEdits() {
    if (R.pendingSaves > 0) return true;
    for (const state of R.saveStates.values()) {
      if (state.pending > 0 || state.dirty.size > 0) return true;
    }
    const active = document.activeElement;
    if (active && active.matches('.cell-input') && R.refs.tablePane.contains(active)) {
      const tr = active.closest('tr.item-row');
      const item = tr ? itemById(tr.dataset.id) : null;
      if (item) {
        const field = active.dataset.field;
        const value = field === 'category_name' ? (active.value.trim() || null) : active.value.trim();
        if (String(value == null ? '' : value) !== String(item[field] == null ? '' : item[field])) {
          return true;
        }
      }
    }
    return false;
  }

  async function waitForSaves(timeout = 5000) {
    const started = Date.now();
    while (R.pendingSaves > 0 && Date.now() - started < timeout) {
      await new Promise((resolve) => window.setTimeout(resolve, 100));
    }
  }

  function setFilter(filter) {
    if (!filter || R.filter === filter) return;
    R.filter = filter;
    renderTable();
  }

  /* ---- 增删行 ---- */

  function addRow() {
    if (R.confirmed || R.busy || !R.currentPageId) return;
    if (R.pendingSaves > 0) {
      waitForSaves().then(addRow);
      return;
    }
    R.busy = true;
    R.refs.addRow.disabled = true;
    const restore = R.refs.addRow.textContent;
    R.refs.addRow.textContent = '添加中…';
    const payload = {
      page_id: Number(R.currentPageId),
      name: '新行',
      price_text: '',
    };
    const lastCategory = R.items.length ? R.items[R.items.length - 1].category_name : null;
    const fallbackCategory = R.categories.length
      ? R.categories.slice().sort((a, b) => (Number(a.sort_order) || 0) - (Number(b.sort_order) || 0))[0].name
      : null;
    const category = lastCategory || fallbackCategory;
    if (category) payload.category_name = category;

    api(`/api/batches/${R.batchId}/draft-items`, { method: 'POST', body: payload })
      .then((response) => {
        if (response && response.summary) R.summary = response.summary;
        if (response && response.item) {
          R.items.push(response.item);
          R.filter = 'all';
          R.needsTableRefresh = true;
          renderStats();
          renderTable();
          renderPageState();
          const tr = findRow(response.item.id);
          const input = tr && tr.querySelector('[data-field="name"]');
          if (input) {
            input.focus();
            input.select();
          }
          toast('已添加一行，请填写名称与价格', 'ok', 3000);
        }
      })
      .catch((err) => toast(err.message || '添加失败', 'error'))
      .finally(() => {
        R.busy = false;
        R.refs.addRow.textContent = restore;
        R.refs.addRow.disabled = false;
      });
  }

  function confirmDeleteItem(item) {
    const body = make('div');
    body.append(make('p', null, `删除「${item.name || '未命名行'}」？`));
    body.append(make('p', null, '删除后无法恢复；如需保留请先记下内容。'));
    openModal({
      title: '删除这一行',
      body,
      okText: '删除',
      tone: 'danger',
      onOk: async () => {
        if (R.pendingSaves > 0) await waitForSaves();
        await api(`/api/draft-items/${item.id}`, { method: 'DELETE' });
        R.items = R.items.filter((entry) => String(entry.id) !== String(item.id));
        R.saveStates.delete(String(item.id));
        R.saveQueues.delete(String(item.id));
        await refreshBatch({ reloadOnChange: false });
        renderTable();
        renderPageState();
        toast('已删除一行', 'ok', 3000);
      },
    });
  }

  /* ---- 识别与轮询 ---- */

  function recognitionActive() {
    if (R.confirmed) return false;
    if (!R.batch) return false;
    if (R.batch.status === 'recognizing') return true;
    if (R.pages.some((page) => page.status === 'running')) return true;
    if (R.job) {
      const status = String(R.job.status || '').toLowerCase();
      if (['running', 'queued', 'pending', 'started', 'in_progress', 'recognizing'].includes(status)) {
        return true;
      }
    }
    return false;
  }

  function startPolling(delay = POLL_MS) {
    if (R.confirmed) return;
    R.pollActive = true;
    schedulePoll(delay);
  }

  function stopPolling() {
    R.pollActive = false;
    if (R.pollTimer) {
      window.clearTimeout(R.pollTimer);
      R.pollTimer = null;
    }
  }

  function schedulePoll(delay = POLL_MS) {
    if (!R.pollActive || R.confirmed || document.hidden) return;
    if (R.pollTimer) window.clearTimeout(R.pollTimer);
    R.pollTimer = window.setTimeout(pollBatch, delay);
  }

  async function pollBatch() {
    R.pollTimer = null;
    if (!R.pollActive || document.hidden || R.confirmed) return;
    if (R.polling) {
      schedulePoll();
      return;
    }
    R.polling = true;
    const previousStatus = currentPageStatus();
    try {
      const data = await api(`/api/batches/${R.batchId}`);
      applyBatchData(data, { fromPoll: true });
      const nextStatus = currentPageStatus();
      if (recognitionActive()) {
        schedulePoll();
      } else {
        R.pollActive = false;
        await finishRecognition(previousStatus !== nextStatus);
      }
    } catch (err) {
      if (R.pollActive) schedulePoll(3000);
    } finally {
      R.polling = false;
      if (R.pollActive && !R.pollTimer) schedulePoll();
    }
  }

  async function finishRecognition(changed) {
    renderStats();
    renderActions();
    renderProgress();
    renderVerifyBar();
    if (R.currentPageId) {
      await refreshCurrentPage();
    } else if (changed) {
      renderTable();
    }
  }

  async function refreshBatch(options = {}) {
    const data = await api(`/api/batches/${R.batchId}`);
    const previousStatus = currentPageStatus();
    applyBatchData(data, { fromPoll: true });
    const nextStatus = currentPageStatus();
    if (options.reloadOnChange !== false && previousStatus !== nextStatus &&
      (nextStatus === 'ok' || nextStatus === 'failed')) {
      await refreshCurrentPage();
    }
    return data;
  }

  async function refreshCurrentPage() {
    if (!R.currentPageId) return;
    if (R.pendingSaves > 0) await waitForSaves();
    await loadPage(R.currentPageId);
  }

  function withExtractMode(payload = {}) {
    const body = Object.assign({}, payload);
    if (CAP.extractionSupported) body.mode = currentMode();
    return body;
  }

  async function recognizeBatch() {
    if (R.busy) return;
    if (R.confirmed) {
      toast('批次已入库，不能重新识别', 'warn');
      return;
    }
    if (!recognitionReady()) {
      toast(recognitionBlockReason() || '识别服务未就绪，无法识别', 'error', 6500);
      return;
    }
    const targets = R.pages
      .filter((page) => page.status === 'pending' || page.status === 'failed')
      .map((page) => page.id);
    if (!targets.length) {
      toast('没有待识别的页面', 'info');
      return;
    }
    R.busy = true;
    renderActions();
    try {
      await api(`/api/batches/${R.batchId}/recognize`, {
        method: 'POST',
        body: withExtractMode({ page_ids: targets }),
      });
      R.modeTouched = true;
      toast('已开始识别，完成后自动刷新', 'info', 3500);
      startPolling(300);
      try { await refreshBatch({ reloadOnChange: false }); } catch (refreshError) { /* 轮询会接管 */ }
    } catch (err) {
      if (err.code === 'edited_rows_present') {
        openModal({
          title: '部分页面有手工修改',
          body: '这些页面上有手工修改的行，重新识别会覆盖它们。仅在确认要放弃这些修改时继续。',
          okText: '覆盖并重新识别',
          tone: 'danger',
          onOk: async () => {
            await api(`/api/batches/${R.batchId}/recognize`, {
              method: 'POST',
              body: withExtractMode({ page_ids: targets, force: true }),
            });
            R.modeTouched = true;
            toast('已开始识别，完成后自动刷新', 'info', 3500);
            startPolling(300);
            try { await refreshBatch({ reloadOnChange: false }); } catch (refreshError) { /* 轮询会接管 */ }
          },
        });
      } else {
        toast(err.message || '启动识别失败', 'error', 6500);
        if (['vlm_not_configured', 'llm_not_configured', 'ocr_unavailable'].includes(err.code)) {
          revealConfigBanner();
          refreshConfigUI().catch(() => {});
        }
      }
    } finally {
      R.busy = false;
      renderActions();
      renderVerifyBar();
    }
  }

  async function recognizePage(pageId, options = {}) {
    if (R.confirmed) return;
    if (!recognitionReady()) {
      toast(recognitionBlockReason() || '识别服务未就绪，无法识别', 'error', 6500);
      return;
    }
    if (R.busy) return;
    R.busy = true;
    renderActions();
    try {
      await api(`/api/pages/${pageId}/recognize`, {
        method: 'POST',
        body: withExtractMode(options.force ? { force: true } : {}),
      });
      R.modeTouched = true;
      toast('已开始识别本页', 'info', 3000);
      startPolling(200);
      try { await refreshBatch({ reloadOnChange: false }); } catch (refreshError) { /* 轮询会接管 */ }
    } catch (err) {
      if (err.code === 'edited_rows_present' && !options.force) {
        openModal({
          title: '该页有手工修改',
          body: '重新识别会覆盖该页现有的手工修改。仅在确认要放弃这些修改时继续。',
          okText: '覆盖并重新识别',
          tone: 'danger',
          onOk: async () => {
            await api(`/api/pages/${pageId}/recognize`, {
              method: 'POST',
              body: withExtractMode({ force: true }),
            });
            R.modeTouched = true;
            toast('已开始识别本页', 'info', 3000);
            startPolling(200);
            try { await refreshBatch({ reloadOnChange: false }); } catch (refreshError) { /* 轮询会接管 */ }
          },
        });
      } else {
        toast(err.message || '启动识别失败', 'error', 6500);
        if (['vlm_not_configured', 'llm_not_configured', 'ocr_unavailable'].includes(err.code)) {
          revealConfigBanner();
          refreshConfigUI().catch(() => {});
        }
      }
    } finally {
      R.busy = false;
      renderActions();
      renderVerifyBar();
    }
  }

  function showSkippedPagesBanner(pageIds) {
    const sorted = pageIds
      .map(Number)
      .filter(Number.isFinite)
      .sort((a, b) => a - b);
    if (!sorted.length) return;
    const labels = sorted.map((id) => {
      const page = R.pages.find((entry) => Number(entry.id) === id);
      return page ? `第 ${page.idx} 页` : `#${id}`;
    });
    if (R.refs.restructureSkipText) {
      R.refs.restructureSkipText.textContent =
        `已跳过 ${labels.length} 页（无 OCR 数据）：${labels.join('、')}。建议先对这些页重新识别。`;
    }
    if (R.refs.restructureSkipBanner) R.refs.restructureSkipBanner.hidden = false;
  }

  function observeSkippedPages(job) {
    const ids = job && Array.isArray(job.skipped_page_ids) ? job.skipped_page_ids : null;
    if (!ids || !ids.length) return;
    const sorted = ids.map(Number).filter(Number.isFinite).sort((a, b) => a - b);
    if (!sorted.length) return;
    const key = sorted.join(',');
    if (!key || key === R.skippedNotifiedIds) return;
    R.skippedNotifiedIds = key;
    showSkippedPagesBanner(sorted);
  }

  function restructurePath(scope, pageId) {
    return scope === 'batch'
      ? `/api/batches/${R.batchId}/restructure`
      : `/api/pages/${pageId}/restructure`;
  }

  async function startRestructure(scope, force = false) {
    if (R.confirmed || R.busy) return false;
    if (!restructureReady()) {
      toast(restructureBlockReason() || '结构化模型不可用，请先在「模型设置」完成配置', 'error', 6000);
      return false;
    }
    if (recognitionActive()) {
      toast('已有任务在运行，请等待完成后再试', 'warn');
      return false;
    }
    if (scope === 'page' && !R.currentPageId) return false;

    R.busy = true;
    renderActions();
    try {
      const pageId = scope === 'page' ? R.currentPageId : null;
      const response = await api(restructurePath(scope, pageId), {
        method: 'POST',
        body: force ? { force: true } : {},
      });
      if (response && response.job) observeSkippedPages(response.job);
      toast(scope === 'batch' ? '已开始整批重新结构化' : '已开始重新结构化本页', 'info', 3500);
      startPolling(250);
      try { await refreshBatch({ reloadOnChange: false }); } catch (refreshError) { /* 轮询会接管 */ }
      return true;
    } catch (err) {
      if (err.code === 'no_ocr_data') {
        toast(
          scope === 'batch'
            ? '部分页面没有 OCR 数据，请先重新识别这些页面。'
            : '该页没有 OCR 数据，请先重新识别。',
          'warn',
          6500
        );
      } else if (err.code === 'edited_rows_present' && !force) {
        openModal({
          title: scope === 'batch' ? '重新结构化会覆盖手工修改' : '该页有手工修改',
          body: '重新结构化会覆盖现有的结构化草稿与人工修改。仅在确认要放弃这些修改时继续。',
          okText: '覆盖并继续',
          tone: 'danger',
          onOk: async () => {
            await startRestructure(scope, true);
          },
        });
      } else if (err.code === 'job_running') {
        toast(err.message || '已有任务在运行', 'warn');
      } else {
        toast(err.message || '重新结构化失败', 'error', 6500);
        if (['llm_not_configured', 'ocr_unavailable'].includes(err.code)) {
          revealConfigBanner();
          refreshConfigUI().catch(() => {});
        }
      }
      return false;
    } finally {
      R.busy = false;
      renderActions();
      renderPageState();
      renderVerifyBar();
    }
  }

  function restructureBatch() {
    startRestructure('batch');
  }

  function restructurePage() {
    startRestructure('page');
  }

  function revealConfigBanner() {
    const banner = byId('config-banner');
    if (banner) banner.hidden = false;
  }

  /* ---- 确认与导出 ---- */

  function confirmBatch() {
    if (R.confirmed || R.busy) return;
    if (recognitionActive()) {
      toast('识别仍在进行，请等待完成后再确认', 'warn');
      return;
    }
    if (!R.reviewedAll) {
      toast('请先勾选「我已对照原图逐项核对」', 'warn');
      return;
    }
    const summary = R.summary || { rows: 0, errors: 0, warnings: 0, low_confidence: 0 };
    if (Number(summary.errors) > 0) {
      toast(`还有 ${summary.errors} 个错误行，修正后才能入库`, 'error');
      return;
    }
    if (!Number(summary.rows)) {
      toast('没有可入库的行', 'warn');
      return;
    }
    if (R.pendingSaves > 0) {
      waitForSaves().then(confirmBatch);
      return;
    }

    const body = make('div');
    body.append(make('p', null, '确认后，本批次草稿将写入正式数据表并锁定为只读。'));
    const stats = make('div', 'modal-stats');
    const lines = [
      ['行数', summary.rows],
      ['错误', summary.errors],
      ['警告', summary.warnings],
      ['低置信', summary.low_confidence],
    ];
    for (const [label, value] of lines) {
      const row = make('div', 'modal-stat');
      row.append(make('span', null, label));
      row.append(make('strong', null, String(value == null ? 0 : value)));
      stats.append(row);
    }
    body.append(stats);
    if (Number(summary.warnings) > 0) {
      body.append(make('p', null, '存在警告行，请确认已逐项对照原图。'));
    }

    openModal({
      title: '确认入库？',
      body,
      okText: '确认入库',
      onOk: async () => {
        R.busy = true;
        try {
          const response = await api(`/api/batches/${R.batchId}/confirm`, {
            method: 'POST',
            body: { reviewed_all: true },
          });
          R.itemsCreated = response && response.items_created != null ? response.items_created : null;
          R.confirmed = true;
          R.batch = Object.assign({}, R.batch, response && response.batch, { status: 'confirmed' });
          R.reviewedAll = true;
          R.refs.reviewedCheckbox.checked = true;
          stopPolling();
          R.saveStates.clear();
          R.saveQueues.clear();
          renderHeader();
          renderModeSelect();
          renderActions();
          renderVerifyBar();
          renderStats();
          renderTable();
          renderProgress();
          renderPageState();
          toast(`已入库${R.itemsCreated != null ? ` ${R.itemsCreated} 行` : ''}`, 'ok', 5000);
        } catch (err) {
          if (err.code === 'confirm_blocked') {
            highlightProblemRows(err.details);
            try {
              await refreshBatch({ reloadOnChange: false });
              renderTable();
            } catch (refreshError) {
              /* 刷新失败不覆盖原始错误 */
            }
          }
          throw err;
        } finally {
          R.busy = false;
        }
      },
    });
  }

  function highlightProblemRows(details) {
    let ids = [];
    if (Array.isArray(details)) {
      ids = details;
    } else if (details && typeof details === 'object') {
      const candidate = details.problem_rows || details.item_ids || details.items ||
        details.ids || details.rows || details.problem_item_ids;
      if (Array.isArray(candidate)) {
        ids = candidate.map((entry) => (entry && typeof entry === 'object' ? entry.id ?? entry.item_id : entry));
      } else if (candidate != null) {
        ids = [candidate];
      } else if (details.item_id != null) {
        ids = [details.item_id];
      }
    }
    ids = ids.map((id) => String(id)).filter(Boolean);
    if (!ids.length) return;
    let first = null;
    for (const id of ids) {
      const tr = findRow(id);
      if (!tr) continue;
      tr.classList.add('is-flagged');
      if (!first) first = tr;
    }
    if (first) {
      first.scrollIntoView({ block: 'center', behavior: 'smooth' });
      window.setTimeout(() => {
        for (const id of ids) {
          const tr = findRow(id);
          if (tr) tr.classList.remove('is-flagged');
        }
      }, 4000);
    }
    toast('存在未解决的问题行，已标记；修正后可再次确认。', 'warn', 6000);
  }

  async function exportBatch(format) {
    if (!R.confirmed) {
      toast('确认入库后才能导出', 'warn');
      return;
    }
    try {
      const response = await fetch(
        `/api/batches/${R.batchId}/export?format=${encodeURIComponent(format)}`
      );
      if (!response.ok) {
        let payload = null;
        try { payload = await response.json(); } catch (err) { payload = null; }
        throw errorFromResponse(response.status, payload);
      }
      const blob = await response.blob();
      const disposition = response.headers.get('content-disposition') || '';
      let filename = `menu2db-${R.batchId}.${format}`;
      const star = /filename\*=UTF-8''([^;]+)/i.exec(disposition);
      const plain = /filename="?([^";]+)"?/i.exec(disposition);
      if (star) {
        try { filename = decodeURIComponent(star[1]); } catch (err) { filename = star[1]; }
      } else if (plain) {
        filename = plain[1];
      }
      const url = URL.createObjectURL(blob);
      const link = make('a');
      link.href = url;
      link.download = filename;
      link.style.display = 'none';
      document.body.append(link);
      link.click();
      link.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 1500);
      toast(`已导出 ${format.toUpperCase()}`, 'ok', 3000);
    } catch (err) {
      toast(err.message || '导出失败', 'error');
    }
  }

  /* ---- 事件绑定 ---- */

  function bindReviewEvents() {
    const r = R.refs;

    r.recognizeAll.addEventListener('click', recognizeBatch);
    if (r.restructureAll) r.restructureAll.addEventListener('click', restructureBatch);
    if (r.pageRestructure) r.pageRestructure.addEventListener('click', restructurePage);
    if (r.batchMode) {
      r.batchMode.addEventListener('change', () => {
        R.mode = r.batchMode.value;
        R.modeTouched = true;
        renderModeSelect();
        renderActions();
        renderPageState();
        renderTabs();
      });
    }
    r.confirmTop.addEventListener('click', confirmBatch);
    r.confirmBtn.addEventListener('click', confirmBatch);
    r.addRow.addEventListener('click', addRow);
    r.pageRecognize.addEventListener('click', () => {
      if (R.currentPageId) recognizePage(R.currentPageId);
    });

    r.reviewedCheckbox.addEventListener('change', () => {
      R.reviewedAll = r.reviewedCheckbox.checked;
      updateConfirmButtons();
    });

    if (r.restructureSkipClose) {
      r.restructureSkipClose.addEventListener('click', () => {
        if (r.restructureSkipBanner) r.restructureSkipBanner.hidden = true;
      });
    }

    r.filterChips.addEventListener('click', (event) => {
      const button = event.target.closest('.chip-filter');
      if (button && button.dataset.filter) setFilter(button.dataset.filter);
    });

    for (const button of r.variantSeg.querySelectorAll('[data-variant]')) {
      button.addEventListener('click', () => {
        if (button.dataset.variant === R.variant) return;
        R.variant = button.dataset.variant;
        renderVariantButtons();
        requestImage();
      });
    }

    r.zoomIn.addEventListener('click', () => setZoom(R.zoom.scale * 1.25));
    r.zoomOut.addEventListener('click', () => setZoom(R.zoom.scale / 1.25));
    r.fitWidth.addEventListener('click', fitWidth);

    r.canvas.addEventListener('wheel', (event) => {
      if (!R.natW) return;
      if (event.target.closest('.canvas-note, .order-toggle')) return;
      event.preventDefault();
      const rect = r.canvas.getBoundingClientRect();
      const factor = Math.exp(-event.deltaY * 0.0015);
      setZoom(R.zoom.scale * factor, event.clientX - rect.left, event.clientY - rect.top);
    }, { passive: false });

    r.canvas.addEventListener('pointerdown', (event) => {
      if (event.button !== 0 || !R.natW) return;
      if (event.target.closest('.canvas-note, .order-toggle, button')) return;
      R.zoom.dragging = true;
      r.canvas.classList.add('is-grabbing');
      const start = { x: event.clientX, y: event.clientY, ox: R.zoom.x, oy: R.zoom.y };
      const onMove = (moveEvent) => {
        if (!R.zoom.dragging) return;
        R.zoom.x = start.ox + (moveEvent.clientX - start.x);
        R.zoom.y = start.oy + (moveEvent.clientY - start.y);
        R.zoom.fit = false;
        clampPan();
        applyTransform();
      };
      const onUp = () => {
        R.zoom.dragging = false;
        r.canvas.classList.remove('is-grabbing');
        window.removeEventListener('pointermove', onMove);
        window.removeEventListener('pointerup', onUp);
        window.removeEventListener('pointercancel', onUp);
      };
      window.addEventListener('pointermove', onMove);
      window.addEventListener('pointerup', onUp);
      window.addEventListener('pointercancel', onUp);
      event.preventDefault();
    });

    r.canvas.addEventListener('dblclick', (event) => {
      if (!R.natW) return;
      if (event.target.closest('.canvas-note, .order-toggle, button')) return;
      if (R.zoom.fit) centerAt(1);
      else fitWidth();
    });

    if (typeof ResizeObserver !== 'undefined') {
      const observer = new ResizeObserver(() => {
        if (!R.natW) return;
        if (R.zoom.fit) fitWidth();
        else { clampPan(); applyTransform(); }
      });
      observer.observe(r.canvas);
    }

    r.orderToggle.addEventListener('click', () => {
      const tableFirst = r.workbench.classList.toggle('table-first');
      r.orderToggle.textContent = tableFirst ? '图片优先' : '表格优先';
      r.orderToggle.setAttribute('aria-label', tableFirst ? '把图片放到上方' : '把表格放到上方');
      window.setTimeout(() => {
        if (R.zoom.fit) fitWidth();
        else { clampPan(); applyTransform(); }
      }, 50);
    });

    r.itemsBody.addEventListener('mouseover', (event) => {
      const row = event.target.closest('tr.item-row');
      if (row) highlightBbox(itemById(row.dataset.id));
      const chip = event.target.closest('[data-tip]');
      if (chip) showTip(chip);
      else hideTip();
    });
    r.itemsBody.addEventListener('mouseout', (event) => {
      if (event.target.closest('[data-tip]')) hideTip();
    });
    r.itemsBody.addEventListener('mouseleave', () => {
      clearBbox();
      hideTip();
    });
    r.itemsBody.addEventListener('focusin', (event) => {
      const row = event.target.closest('tr.item-row');
      if (row) highlightBbox(itemById(row.dataset.id));
    });
    r.itemsBody.addEventListener('focusout', () => {
      window.setTimeout(() => {
        if (!R.refs.itemsBody.contains(document.activeElement)) clearBbox();
      }, 0);
    });

    r.tableScroll.addEventListener('scroll', hideTip, { passive: true });

    r.tablePane.addEventListener('focusout', (event) => {
      if (r.tablePane.contains(event.relatedTarget)) return;
      if (R.pendingSaves === 0) maybeRefreshTable();
    });

    document.addEventListener('visibilitychange', () => {
      if (document.hidden) {
        if (R.pollTimer) {
          window.clearTimeout(R.pollTimer);
          R.pollTimer = null;
        }
      } else if (R.pollActive && !R.confirmed) {
        schedulePoll(300);
      }
    });

    window.addEventListener('beforeunload', (event) => {
      if (hasUnsavedEdits()) {
        event.preventDefault();
        event.returnValue = '';
      }
    });

    window.addEventListener('scroll', hideTip, { passive: true });
  }

  function showTip(target) {
    const text = target.dataset.tip;
    if (!text) return;
    if (!R.tip) {
      R.tip = make('div', 'tip');
      R.tip.hidden = true;
      document.body.append(R.tip);
    }
    R.tip.textContent = text;
    R.tip.hidden = false;
    const rect = target.getBoundingClientRect();
    const tipRect = R.tip.getBoundingClientRect();
    let left = rect.left;
    let top = rect.bottom + 6;
    if (left + tipRect.width > window.innerWidth - 8) {
      left = window.innerWidth - tipRect.width - 8;
    }
    if (top + tipRect.height > window.innerHeight - 8) {
      top = rect.top - tipRect.height - 6;
    }
    R.tip.style.left = `${Math.max(8, left)}px`;
    R.tip.style.top = `${Math.max(8, top)}px`;
  }

  function hideTip() {
    if (R.tip) R.tip.hidden = true;
  }

  /* --------------------------- 启动 --------------------------- */

  function start() {
    const page = document.body.dataset.page;
    if (page === 'upload') initUpload();
    else if (page === 'review') initReview();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', start, { once: true });
  } else {
    start();
  }
})();

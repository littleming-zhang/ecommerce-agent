import { request, apiFetch, loadIdentity, bindLogout } from './api.js';
let currentUser = null;
const topAvatar = document.querySelector('#top-avatar');
const topUser = document.querySelector('#top-user');
const messagesEl = document.querySelector('#messages');
const historyBanner = document.querySelector('#history-banner');
const welcomeEl = document.querySelector('#welcome');
const form = document.querySelector('#chat-form');
const input = document.querySelector('#message-input');
const sendButton = document.querySelector('#send-button');
const uploadEvidenceBtn = document.querySelector('#upload-evidence-btn');
const evidenceFileInput = document.querySelector('#evidence-file-input');
const evidenceOrderSelect = document.querySelector('#evidence-order-select');
const errorEl = document.querySelector('#error-message');
const chatAgentAvatar = document.querySelector('#chat-agent-avatar');
const chatAgentTitle = document.querySelector('#chat-agent-title');
const chatAgentSubtitle = document.querySelector('#chat-agent-subtitle');
const serviceModeTag = document.querySelector('#service-mode-tag');

let busy = false;
let history = [];
let hasMoreHistory = false;
let nextBeforeId = null;
let loadingOlder = false;
let reconnecting = false;
let reconnectDelayMs = 1000;
let activeTurn = null;        // { controller, fragments, streamRow, streamedText, hasCard }
let queuedFollowUps = [];     // 时机 2b：AI 已吐出大段干货时，用户补发消息顺接排队不删屏
let currentHandoffMode = 'BOT_ACTIVE';
let currentHandoffUserId = 'U001';
let pendingEvidence = null;
const PREEMPT_CHAR_LIMIT = 15; // 时机 1/2a：未吐字或刚吐 <=15 字客套开头时允许静默抢占合并
function pendingChatKey() { return `ecommerce.pendingChat.${currentUser.user_id}`; }
function chatRequestId(message) {
  try {
    const previous = JSON.parse(sessionStorage.getItem(pendingChatKey()) || 'null');
    if (previous && previous.message === message) return previous.id;
  } catch {}
  const id = crypto.randomUUID();
  try { sessionStorage.setItem(pendingChatKey(), JSON.stringify({ id, message })); } catch {}
  return id;
}
function finishChatRequest(id) {
  try {
    const pending = JSON.parse(sessionStorage.getItem(pendingChatKey()) || 'null');
    if (pending && pending.id === id) sessionStorage.removeItem(pendingChatKey());
  } catch {}
}
async function settlePendingChat() {
  try {
    const pending = JSON.parse(sessionStorage.getItem(pendingChatKey()) || 'null');
    if (!pending) return;
    const state = await request(`/api/runs/status?request_id=${encodeURIComponent(pending.id)}`);
    if ((state.stage === 'COMPLETED' && state.delivered) || state.stage === 'CANCELLED' || state.stage === 'EXPIRED') {
      finishChatRequest(pending.id);
    }
  } catch {} // 尚未被服务端接受或仍在离线时，保留原编号供重试。
}

function updateHandoffHeader(handoffState) {
  const mode = (handoffState && handoffState.mode) || 'BOT_ACTIVE';
  currentHandoffMode = mode;
  const isHuman = mode === 'HUMAN_ASSIGNED';
  if (chatAgentAvatar) chatAgentAvatar.textContent = isHuman ? '专' : '✦';
  if (chatAgentTitle) {
    chatAgentTitle.textContent = isHuman
      ? `极客数码售后专员（${handoffState.agent_name || '人工服务中'}）`
      : '极客数码智能客服';
  }
  if (chatAgentSubtitle) {
    chatAgentSubtitle.textContent = isHuman
      ? '● 人工专员正在为您服务'
      : '● 在线 · 为您解答选购与售后问题';
  }
  if (serviceModeTag) {
    serviceModeTag.textContent = isHuman ? '人工专员' : 'AI 助手';
    serviceModeTag.classList.toggle('human-mode', isHuman);
  }
}

async function scheduleGatewayReconnect() {
  if (reconnecting) return;
  reconnecting = true;
  reconnectDelayMs = 1000;
  showError('网关维护或网络波动，正在自动重连…');

  const probe = async () => {
    try {
      const resp = await fetch('/api/health', { credentials: 'same-origin' });
      if (resp.ok) {
        setAccount(await request('/api/session'));
        showError('');
        reconnecting = false;
        reconnectDelayMs = 1000;
        return;
      }
    } catch {
      // 网关仍在重启中，按指数退避继续探测
    }
    window.setTimeout(probe, reconnectDelayMs);
    reconnectDelayMs = Math.min(5000, reconnectDelayMs * 2);
  };

  window.setTimeout(probe, reconnectDelayMs);
}

function showError(message) {
  errorEl.textContent = message || '';
  errorEl.hidden = !message;
}

function showBuyerNotice(message, isError = false) {
  const notice = document.querySelector('#buyer-notice');
  notice.textContent = message;
  notice.hidden = false;
  notice.style.color = isError ? '#b33d3d' : '';
}

function setBusy(value) {
  busy = value;
  // 保持输入框可继续打字，支持买家拆条补发或中断重发
  if (uploadEvidenceBtn) uploadEvidenceBtn.disabled = value;
  sendButton.disabled = !input.value.trim();
  if (!value) input.focus();
}

function updateHistoryBanner() {
  historyBanner.replaceChildren();
  if (history.length === 0) {
    historyBanner.hidden = true;
    return;
  }
  historyBanner.hidden = false;
  if (loadingOlder) {
    historyBanner.textContent = '正在加载更早的对话记录…';
  } else if (hasMoreHistory) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '↑ 向上滑动或点击加载更早的对话记录';
    btn.addEventListener('click', loadOlderHistory);
    historyBanner.append(btn);
  } else {
    historyBanner.textContent = '— 已显示全部历史对话 —';
  }
}

function buildOrderCardElement(card) {
  const box = document.createElement('div');
  box.className = 'order-card';

  const head = document.createElement('div');
  head.className = 'order-card-head';
  const title = document.createElement('strong');
  title.textContent = `${card.product_name} × ${card.quantity}`;
  const tag = document.createElement('span');
  tag.className = `status-pill ${card.status === 'CONFIRMED' ? 'APPROVED' : (card.status === 'CANCELLED' ? 'REJECTED' : 'PENDING')}`;
  tag.textContent = card.status === 'CONFIRMED' ? '已下单' : (card.status === 'CANCELLED' ? '已取消' : '待确认下单');
  head.append(title, tag);

  const row1 = document.createElement('div');
  row1.className = 'order-card-row';
  const r1l = document.createElement('span'); r1l.textContent = '商品原价';
  const r1r = document.createElement('span'); r1r.textContent = `¥${Number(card.original_amount).toFixed(2)}`;
  row1.append(r1l, r1r);

  const row2 = document.createElement('div');
  row2.className = 'order-card-row';
  const r2l = document.createElement('span'); r2l.textContent = '满减优惠';
  const r2r = document.createElement('span'); r2r.textContent = `-¥${Number(card.coupon_discount || 0).toFixed(2)}`;
  row2.append(r2l, r2r);

  const total = document.createElement('div');
  total.className = 'order-card-total';
  const tl = document.createElement('span'); tl.textContent = '实付总额';
  const tr = document.createElement('span'); tr.textContent = `¥${Number(card.paid_amount).toFixed(2)}`;
  total.append(tl, tr);

  box.append(head, row1, row2, total);

  if (card.status === 'PENDING_CONFIRM') {
    const addrInput = document.createElement('input');
    addrInput.type = 'text';
    addrInput.className = 'order-card-addr';
    addrInput.value = card.shipping_address || '';
    addrInput.placeholder = '确认或微调收货地址';

    const btnRow = document.createElement('div');
    btnRow.className = 'btn-row';

    const confirmBtn = document.createElement('button');
    confirmBtn.type = 'button';
    confirmBtn.className = 'approve-btn';
    confirmBtn.textContent = '✓ 确认下单';

    const cancelBtn = document.createElement('button');
    cancelBtn.type = 'button';
    cancelBtn.className = 'reject-btn';
    cancelBtn.textContent = '取消';

    const submitDecision = async (approve) => {
      confirmBtn.disabled = true;
      cancelBtn.disabled = true;
      try {
        const res = await request('/api/orders/confirm', {
          method: 'POST',
          body: JSON.stringify({
            draft_id: card.draft_id,
            approve,
            shipping_address: addrInput.value.trim(),
          }),
        });
        card.status = res.order.order_card.status;
        card.order_id = res.order.order_card.order_id;
        card.shipping_address = res.order.order_card.shipping_address;
        box.replaceWith(buildOrderCardElement(card));
        if (res.receipt_message) {
          history.push(res.receipt_message);
          messagesEl.append(createMessageRow(res.receipt_message));
          messagesEl.scrollTop = messagesEl.scrollHeight;
        }
      } catch (err) {
        confirmBtn.disabled = false;
        cancelBtn.disabled = false;
        showError(err.message);
      }
    };

    confirmBtn.addEventListener('click', () => submitDecision(true));
    cancelBtn.addEventListener('click', () => submitDecision(false));
    btnRow.append(confirmBtn, cancelBtn);
    box.append(addrInput, btnRow);
  } else {
    const addrLine = document.createElement('div');
    addrLine.className = 'meta-line';
    addrLine.textContent = `收货地址：${card.shipping_address || ''}`;
    const st = document.createElement('div');
    st.className = `order-card-status ${card.status}`;
    st.textContent = card.status === 'CONFIRMED'
      ? `✓ 已确认下单（新订单号：${card.order_id}，待发货）`
      : '已取消该下单草稿';
    box.append(addrLine, st);
  }

  return box;
}

function buildEvidenceCardElement(card) {
  const box = document.createElement('div');
  box.className = 'evidence-card';
  const safeUrl = String(card.image_url || '').startsWith('/api/uploads/') ? card.image_url : '';

  if (safeUrl) {
    const link = document.createElement('a');
    link.className = 'evidence-thumb-link';
    link.href = safeUrl;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    const img = document.createElement('img');
    img.className = 'evidence-thumb';
    img.src = safeUrl;
    img.alt = `买家上传凭证 ${card.evidence_id || ''}`;
    link.append(img);
    box.append(link);
  }

  const analysis = card.analysis || {};
  const row = document.createElement('div');
  row.className = 'evidence-vlm-row';
  const tag = document.createElement('span');
  tag.className = analysis.damage_or_defect_detected ? 'evidence-tag defect' : 'evidence-tag';
  tag.textContent = analysis.evidence_type_label || '图片凭证';
  const modeSpan = document.createElement('small');
  modeSpan.style.color = '#64748b';
  modeSpan.textContent = String(card.vision_mode || '').startsWith('vlm:') ? 'VLM 已核验' : '原图留档';
  row.append(tag, modeSpan);
  box.append(row);

  if (analysis.summary) {
    const sum = document.createElement('div');
    sum.className = 'evidence-summary';
    sum.textContent = analysis.summary;
    box.append(sum);
  }
  return box;
}

function buildFeedbackBar(item) {
  const wrap = document.createElement('div');
  const bar = document.createElement('div');
  bar.className = 'feedback-bar';

  const upBtn = document.createElement('button');
  upBtn.type = 'button';
  upBtn.className = 'fb-btn';
  upBtn.textContent = '👍 有帮助';

  const downBtn = document.createElement('button');
  downBtn.type = 'button';
  downBtn.className = 'fb-btn';
  downBtn.textContent = '👎 需改进';

  const reasonBox = document.createElement('div');
  reasonBox.className = 'fb-reason-box';
  reasonBox.hidden = true;

  const reasonInput = document.createElement('input');
  reasonInput.type = 'text';
  reasonInput.className = 'fb-reason-input';
  reasonInput.placeholder = '哪里不对？如：遗漏了赠品提醒/金额不对（可选）';

  const submitDownBtn = document.createElement('button');
  submitDownBtn.type = 'button';
  submitDownBtn.className = 'mini-action-btn';
  submitDownBtn.textContent = '提交纠偏';

  const sendFeedback = async (rating, reasonText = '') => {
    try {
      const res = await request('/api/feedback', {
        method: 'POST',
        body: JSON.stringify({
          message_id: item.id,
          rating,
          reason: reasonText,
        }),
      });
      upBtn.classList.toggle('active-up', rating === 'up');
      downBtn.classList.toggle('active-down', rating === 'down');
      reasonBox.hidden = true;
      showBuyerNotice(
        rating === 'down'
          ? '感谢反馈，我们会改进服务。'
          : '已记录买家好评（CSAT 已更新）'
      );
    } catch (err) {
      showError(err.message);
    }
  };

  upBtn.addEventListener('click', () => sendFeedback('up', ''));
  downBtn.addEventListener('click', () => {
    reasonBox.hidden = !reasonBox.hidden;
    if (!reasonBox.hidden) reasonInput.focus();
  });
  submitDownBtn.addEventListener('click', () => sendFeedback('down', reasonInput.value.trim()));
  reasonInput.addEventListener('keydown', ev => {
    if (ev.key === 'Enter') {
      ev.preventDefault();
      sendFeedback('down', reasonInput.value.trim());
    }
  });

  bar.append(upBtn, downBtn);
  reasonBox.append(reasonInput, submitDownBtn);
  wrap.append(bar, reasonBox);
  return wrap;
}

function createMessageRow(item) {
  const row = document.createElement('div');
  row.className = `message-row ${item.role}`;
  if (item.id != null) row.dataset.msgId = String(item.id);

  const avatar = document.createElement('div');
  avatar.className = 'message-avatar';
  if (item.role === 'human_agent') {
    avatar.textContent = '专';
  } else if (item.role === 'assistant') {
    avatar.textContent = '✦';
  } else {
    avatar.textContent = (topUser.textContent || '我').charAt(0);
  }

  const bubble = document.createElement('div');
  const text = String(item.content || '');
  const isReceipt =
    item.role === 'assistant' &&
    (text.startsWith('[审批回执]') ||
      text.startsWith('[下单回执]') ||
      text.startsWith('[人工接入]') ||
      text.startsWith('[人工结案回执]'));
  bubble.className = isReceipt ? 'message-bubble receipt' : 'message-bubble';

  if (item.role === 'human_agent') {
    const roleTag = document.createElement('div');
    roleTag.className = 'human-role-tag';
    roleTag.textContent = '售后人工专员';
    bubble.append(roleTag);
  }

  const isOnlyEvidencePlaceholder =
    item.card && item.card.type === 'evidence_image' && text === '[上传图片凭证]';
  if (!isOnlyEvidencePlaceholder) {
    const contentSpan = document.createElement('div');
    contentSpan.className = 'bubble-text';
    contentSpan.textContent = text;
    bubble.append(contentSpan);
  }

  if (item.card && item.card.type === 'order_draft') {
    bubble.append(buildOrderCardElement(item.card));
  } else if (item.card && item.card.type === 'evidence_image') {
    bubble.append(buildEvidenceCardElement(item.card));
  }

  if (item.role === 'assistant' && !isReceipt && item.id != null) {
    bubble.append(buildFeedbackBar(item));
  }

  row.append(avatar, bubble);
  return row;
}

function renderFullHistory(items, hasMore, beforeId) {
  history = items || [];
  hasMoreHistory = Boolean(hasMore);
  nextBeforeId = beforeId ?? null;
  messagesEl.querySelectorAll('.message-row').forEach(el => el.remove());
  welcomeEl.hidden = history.length > 0;
  for (const item of history) {
    messagesEl.append(createMessageRow(item));
  }
  updateHistoryBanner();
  messagesEl.scrollTop = messagesEl.scrollHeight;
}

async function loadOlderHistory() {
  if (!hasMoreHistory || loadingOlder || nextBeforeId == null) return;
  loadingOlder = true;
  updateHistoryBanner();
  const prevScrollHeight = messagesEl.scrollHeight;
  const prevScrollTop = messagesEl.scrollTop;

  try {
    const page = await request(`/api/history?before_id=${encodeURIComponent(nextBeforeId)}&limit=15`);
    const older = page.messages || [];
    hasMoreHistory = Boolean(page.has_more);
    nextBeforeId = page.next_before_id ?? null;

    if (older.length > 0) {
      history = [...older, ...history];
      const firstRow = messagesEl.querySelector('.message-row');
      const frag = document.createDocumentFragment();
      for (const item of older) {
        frag.append(createMessageRow(item));
      }
      if (firstRow) {
        messagesEl.insertBefore(frag, firstRow);
      } else {
        messagesEl.append(frag);
      }
      // 精准保持当前视口锚点，绝不向上/向下跳动
      const delta = messagesEl.scrollHeight - prevScrollHeight;
      messagesEl.scrollTop = prevScrollTop + delta;
    }
  } catch (err) {
    showError(`加载历史记录失败：${err.message}`);
  } finally {
    loadingOlder = false;
    updateHistoryBanner();
  }
}

messagesEl.addEventListener('scroll', () => {
  if (messagesEl.scrollTop <= 48 && hasMoreHistory && !loadingOlder && !busy) {
    loadOlderHistory();
  }
});

function setAccount(state) {
  topAvatar.textContent = state.user.name.charAt(0);
  topUser.textContent = `${state.user.name} (${state.user.id})`;
  currentHandoffUserId = state.user.id;
  evidenceOrderSelect.replaceChildren(new Option('普通咨询图片（不关联退款）', ''));
  for (const order of state.orders || []) {
    evidenceOrderSelect.add(new Option(`${order.order_id} · ${order.product_name}`, order.order_id));
  }
  updateHandoffHeader(state.handoff);
  renderFullHistory(state.messages, state.has_more, state.next_before_id);
  void settlePendingChat();
}

function handleUserSubmit(rawText) {
  showError('');
  input.value = '';
  input.style.height = 'auto';
  sendButton.disabled = true;
  welcomeEl.hidden = true;

  // 买家气泡 0ms 立刻上屏（绝不阻塞输入，绝不弹人工等待横幅）
  const rowEl = createMessageRow({ role: 'user', content: rawText });
  messagesEl.append(rowEl);
  messagesEl.scrollTop = messagesEl.scrollHeight;
  const newFrag = { text: rawText, rowEl };

  // 若当前处于【人工专员接管中】：AI 彻底静默，直接发送买家消息给人工坐席台（不显示 AI 占位气泡）
  if (currentHandoffMode === 'HUMAN_ASSIGNED') {
    sendHumanModeMessage(rawText, rowEl);
    return;
  }

  // 时机 3：当前无在途生成 -> 0ms 立刻发出去！
  if (!activeTurn) {
    startStreamTurn([newFrag], false);
    return;
  }

  // 时机 1 & 2a：AI 还没吐字，或刚吐出 <=15 字客套开头且无卡片 -> 静默抢占并合并重发（后端 cancel_event 真取消，零幽灵回复）
  if (activeTurn.streamedText.length <= PREEMPT_CHAR_LIMIT && !activeTurn.hasCard) {
    const superseded = activeTurn;
    activeTurn = null;
    superseded.streamRow.remove();
    superseded.controller.abort();
    const mergedFragments = [...superseded.fragments, newFrag];
    startStreamTurn(mergedFragments, true);
    return;
  }

  // 时机 2b：AI 已经吐出 >15 字实质干货或下单卡片 -> 绝不删用户正在读的内容，放入顺接队列等当前气泡说完无缝接上！
  queuedFollowUps.push(newFrag);
}

async function sendHumanModeMessage(message, rowEl) {
  try {
    const res = await request('/api/chat', {
      method: 'POST',
      body: JSON.stringify({ message }),
    });
    if (res.messages && res.messages.length > 0) {
      const last = res.messages[res.messages.length - 1];
      if (last && last.role === 'user') {
        rowEl.dataset.msgId = String(last.id);
        history.push(last);
      }
    }
  } catch (err) {
    showError(err.message);
  }
}

async function startStreamTurn(fragments, supersede = false) {
  showError('');
  setBusy(true);
  welcomeEl.hidden = true;

  const message = fragments.map(item => item.text).join('\n');
  const requestId = chatRequestId(message);
  const tempUserRows = fragments.map(item => item.rowEl);

  const streamRow = createMessageRow({ role: 'assistant', content: '' });
  const bubble = streamRow.querySelector('.message-bubble');
  const textEl = streamRow.querySelector('.bubble-text');

  const statusEl = document.createElement('div');
  statusEl.className = 'stream-status';
  statusEl.textContent = '对方正在输入…';
  bubble.insertBefore(statusEl, textEl);

  messagesEl.append(streamRow);
  messagesEl.scrollTop = messagesEl.scrollHeight;

  const controller = new AbortController();
  const turn = {
    controller,
    fragments,
    streamRow,
    streamedText: '',
    hasCard: false,
  };
  activeTurn = turn;

  let attachedCard = null;
  let finalDone = null;

  try {
    const response = await apiFetch('/api/chat/stream', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, supersede, request_id: requestId }),
      signal: controller.signal,
    });

    if (!response.ok) {
      let errData = {};
      try { errData = await response.json(); } catch {}
      if (response.status === 503) {
        scheduleGatewayReconnect();
      }
      throw new Error(errData.error || '请求失败，请稍后重试。');
    }

    const reader = response.body.getReader();
    const decoder = new TextDecoder('utf-8');
    let buffer = '';

    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      if (activeTurn !== turn) break;
      buffer += decoder.decode(value, { stream: true });

      const frames = buffer.split('\n\n');
      buffer = frames.pop() || '';

      for (const frame of frames) {
        if (!frame.trim() || activeTurn !== turn) continue;
        let eventName = 'message';
        let dataLine = '';
        for (const line of frame.split('\n')) {
          if (line.startsWith('event:')) eventName = line.slice(6).trim();
          else if (line.startsWith('data:')) dataLine += line.slice(5).trim();
        }
        if (!dataLine) continue;
        const payload = JSON.parse(dataLine);

        if (eventName === 'status') {
          statusEl.hidden = false;
          statusEl.textContent = payload.text || '正在核实处理…';
          messagesEl.scrollTop = messagesEl.scrollHeight;
        } else if (eventName === 'delta') {
          statusEl.hidden = true;
          turn.streamedText += payload.text || '';
          textEl.textContent = turn.streamedText;
          messagesEl.scrollTop = messagesEl.scrollHeight;
        } else if (eventName === 'card' && payload.card) {
          attachedCard = payload.card;
          turn.hasCard = true;
        } else if (eventName === 'done') {
          finalDone = payload;
        } else if (eventName === 'cancelled') {
          finishChatRequest(requestId);
          return;
        } else if (eventName === 'error') {
          if (payload.request_reusable === false) finishChatRequest(requestId);
          throw new Error(payload.error || '模型服务暂时不可用，请稍后重试。');
        }
      }
    }

    if (activeTurn !== turn) return;

    if (!finalDone) throw new Error('连接中断，处理结果将自动核验，请重连后查看或重试原消息。');
    finishChatRequest(requestId);

    statusEl.remove();
    if (finalDone && finalDone.human_assigned && finalDone.user_message) {
      streamRow.remove();
      tempUserRows[tempUserRows.length - 1].dataset.msgId = String(finalDone.user_message.id);
      history.push(finalDone.user_message);
      updateHandoffHeader(finalDone.handoff);
      updateHistoryBanner();
    } else if (finalDone && finalDone.user_message && finalDone.assistant_message) {
      tempUserRows[tempUserRows.length - 1].dataset.msgId = String(finalDone.user_message.id);
      const finalAssistant = {
        ...finalDone.assistant_message,
        card: finalDone.assistant_message.card || attachedCard || undefined,
      };
      streamRow.replaceWith(createMessageRow(finalAssistant));
      history.push(finalDone.user_message, finalAssistant);
      updateHistoryBanner();
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  } catch (error) {
    if (activeTurn !== turn || (error && error.name === 'AbortError')) {
      // 已被时机 1/2a 的新消息抢占合并，静默退出
      return;
    }
    statusEl.remove();
    const isNetworkOrGatewayDrop =
      error instanceof TypeError || /Failed to fetch|维护重启|连接中断|network/i.test(String(error.message || ''));

    if (turn.streamedText) {
      textEl.textContent = `${turn.streamedText}\n\n（连接中断，系统将核验处理结果，重连后可查看）`;
      input.value = message;
    } else {
      tempUserRows.forEach(r => r.remove());
      streamRow.remove();
      welcomeEl.hidden = history.length > 0;
      input.value = message;
    }
    showError(isNetworkOrGatewayDrop ? '网关维护或网络中断，正在尝试自动重连…' : error.message);
    if (isNetworkOrGatewayDrop) {
      scheduleGatewayReconnect();
    }
  } finally {
    if (activeTurn === turn) {
      activeTurn = null;
      if (queuedFollowUps.length > 0) {
        // 时机 2b 顺接：当前干货回复刚落盘，立即自动接上排队的后续消息！
        const nextBatch = queuedFollowUps;
        queuedFollowUps = [];
        startStreamTurn(nextBatch, false);
      } else {
        setBusy(false);
      }
    }
  }
}

form.addEventListener('submit', event => {
  event.preventDefault();
  const message = input.value.trim();
  if (!message) return;
  handleUserSubmit(message);
});

if (uploadEvidenceBtn && evidenceFileInput) {
  uploadEvidenceBtn.addEventListener('click', () => {
    if (busy) return;
    evidenceFileInput.value = '';
    evidenceFileInput.click();
  });

  evidenceFileInput.addEventListener('change', async () => {
    const file = evidenceFileInput.files && evidenceFileInput.files[0];
    if (!file) return;
    if (file.size > 4 * 1024 * 1024) {
      showError('单张图片凭证不能超过 4MB，请压缩后再试。');
      return;
    }
    const note = input.value.trim();
    const orderId = evidenceOrderSelect.value;
    const fingerprint = `${file.name}:${file.size}:${file.lastModified}:${note}:${orderId}`;
    if (!pendingEvidence || pendingEvidence.fingerprint !== fingerprint) {
      pendingEvidence = { fingerprint, requestId: crypto.randomUUID() };
    }
    showError('');
    welcomeEl.hidden = true;
    setBusy(true);

    const loadingRow = createMessageRow({
      role: 'assistant',
      content: '正在安全留档并用视觉模型核验您上传的图片凭证…',
    });
    messagesEl.append(loadingRow);
    messagesEl.scrollTop = messagesEl.scrollHeight;

    try {
      const dataUrl = await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(String(reader.result || ''));
        reader.onerror = () => reject(new Error('读取图片文件失败'));
        reader.readAsDataURL(file);
      });
      const res = await request('/api/upload/evidence', {
        method: 'POST',
        body: JSON.stringify({ data_url: dataUrl, note, order_id: orderId, request_id: pendingEvidence.requestId }),
      });
      pendingEvidence = null;
      input.value = '';
      input.style.height = 'auto';
      loadingRow.remove();

      if (res.user_message) {
        history.push(res.user_message);
        messagesEl.append(createMessageRow(res.user_message));
      }
      if (res.assistant_message) {
        history.push(res.assistant_message);
        messagesEl.append(createMessageRow(res.assistant_message));
      }
      if (res.handoff) updateHandoffHeader(res.handoff);
      updateHistoryBanner();
      messagesEl.scrollTop = messagesEl.scrollHeight;
      showBuyerNotice(`已收到图片凭证 ${res.evidence.evidence_id}，原图与核验结论已同步至人工坐席台！`);
    } catch (err) {
      loadingRow.remove();
      welcomeEl.hidden = history.length > 0;
      showError(`图片上传失败：${err.message}`);
    } finally {
      setBusy(false);
    }
  });
}

input.addEventListener('input', () => {
  sendButton.disabled = !input.value.trim();
  input.style.height = 'auto';
  input.style.height = `${Math.min(input.scrollHeight, 150)}px`;
});

input.addEventListener('keydown', event => {
  if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});

document.querySelectorAll('[data-prompt]').forEach(button => {
  button.addEventListener('click', () => {
    if (busy) return;
    input.value = button.dataset.prompt;
    input.dispatchEvent(new Event('input'));
    input.focus();
  });
});

async function pollEvents() {
  if (busy) return;
  try {
    const lastId = history.reduce((mx, m) => (m && m.id != null ? Math.max(mx, Number(m.id)) : mx), 0);
    const url = `/api/events?after_id=${encodeURIComponent(lastId)}`;
    const result = await request(url);
    if (result.handoff) {
      updateHandoffHeader(result.handoff);
    }
    const incoming = [...(result.events || []), ...(result.new_messages || [])];
    if (incoming.length > 0 && !busy) {
      void settlePendingChat();
      welcomeEl.hidden = true;
      for (const evMsg of incoming) {
        if (!history.some(h => h.id === evMsg.id)) {
          history.push(evMsg);
          messagesEl.append(createMessageRow(evMsg));
        }
      }
      updateHistoryBanner();
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
  } catch (err) {
    if (err instanceof TypeError) {
      scheduleGatewayReconnect();
    }
  }
}


bindLogout();
loadIdentity('buyer').then(async user => {
  currentUser = user;
  setAccount(await request('/api/session'));
  window.setInterval(pollEvents, 2000);
}).catch(error => showError(error.message));

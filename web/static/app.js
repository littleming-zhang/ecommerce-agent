const accountSelect = document.querySelector('#account-select');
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
const errorEl = document.querySelector('#error-message');
const chatAgentAvatar = document.querySelector('#chat-agent-avatar');
const chatAgentTitle = document.querySelector('#chat-agent-title');
const chatAgentSubtitle = document.querySelector('#chat-agent-subtitle');
const serviceModeTag = document.querySelector('#service-mode-tag');

// 商家后台 DOM
const kpiPending = document.querySelector('#kpi-pending');
const kpiTurns = document.querySelector('#kpi-turns');
const kpiCache = document.querySelector('#kpi-cache');
const kpiCost = document.querySelector('#kpi-cost');
const pendingBadge = document.querySelector('#pending-badge');
const handoffBadge = document.querySelector('#handoff-badge');
const badcaseBadge = document.querySelector('#badcase-badge');
const merchantToast = document.querySelector('#merchant-toast');
const approvalsList = document.querySelector('#approvals-list');
const handoffCurrentTitle = document.querySelector('#handoff-current-title');
const handoffSentimentPill = document.querySelector('#handoff-sentiment-pill');
const handoffModeDesc = document.querySelector('#handoff-mode-desc');
const handoffTakeoverActions = document.querySelector('#handoff-takeover-actions');
const handoffTakeoverBtn = document.querySelector('#handoff-takeover-btn');
const handoffReplyPanel = document.querySelector('#handoff-reply-panel');
const humanReplyInput = document.querySelector('#human-reply-input');
const humanReplySendBtn = document.querySelector('#human-reply-send-btn');
const humanReleaseNote = document.querySelector('#human-release-note');
const humanReleaseBtn = document.querySelector('#human-release-btn');
const handoffQueueList = document.querySelector('#handoff-queue-list');
const handoffEvidenceList = document.querySelector('#handoff-evidence-list');
const evolutionPanel = document.querySelector('#evolution-panel');
const trajectoriesList = document.querySelector('#trajectories-list');
const memoryPanel = document.querySelector('#memory-panel');
const policyForm = document.querySelector('#policy-form');
const cfgRefund = document.querySelector('#cfg-refund');
const cfgPp = document.querySelector('#cfg-pp');
const cfgCoupon = document.querySelector('#cfg-coupon');
const cfgHighRisk = document.querySelector('#cfg-high-risk');
const refreshMerchantBtn = document.querySelector('#refresh-merchant-btn');
const resetDemoBtn = document.querySelector('#reset-demo-btn');

let busy = false;
let history = [];
let hasMoreHistory = false;
let nextBeforeId = null;
let loadingOlder = false;
let configDirty = false;
let reconnecting = false;
let reconnectDelayMs = 1000;
let activeTurn = null;        // { controller, fragments, streamRow, streamedText, hasCard }
let queuedFollowUps = [];     // 时机 2b：AI 已吐出大段干货时，用户补发消息顺接排队不删屏
let currentHandoffMode = 'BOT_ACTIVE';
let currentHandoffUserId = 'U001';
const PREEMPT_CHAR_LIMIT = 15; // 时机 1/2a：未吐字或刚吐 <=15 字客套开头时允许静默抢占合并

function updateHandoffHeader(handoffState) {
  const mode = (handoffState && handoffState.mode) || 'BOT_ACTIVE';
  currentHandoffMode = mode;
  const isHuman = mode === 'HUMAN_ASSIGNED';
  if (chatAgentAvatar) chatAgentAvatar.textContent = isHuman ? '专' : '✦';
  if (chatAgentTitle) {
    chatAgentTitle.textContent = isHuman
      ? `极客数码售后专员（${handoffState.agent_name || '人工服务中'}）`
      : '极客数码智能客服（买家视角）';
  }
  if (chatAgentSubtitle) {
    chatAgentSubtitle.textContent = isHuman
      ? '● 人工专员一对一服务中（AI 已自动静默，消息直达人工坐席）'
      : '● 在线 · Hybrid RAG + Guardrail 护栏保护';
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
        const [state, merchant] = await Promise.all([
          request('/api/session'),
          request('/api/merchant/state'),
        ]);
        setAccount(state);
        renderMerchantState(merchant);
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

async function request(path, options = {}) {
  const response = await fetch(path, {
    credentials: 'same-origin',
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  let data;
  try { data = await response.json(); }
  catch { throw new Error('服务返回了无法读取的内容，请刷新页面重试。'); }
  if (!response.ok) throw new Error(data.error || '请求失败，请稍后重试。');
  return data;
}

function showError(message) {
  errorEl.textContent = message || '';
  errorEl.hidden = !message;
}

function showMerchantToast(message, isError = false) {
  merchantToast.textContent = message || '';
  merchantToast.className = isError ? 'merchant-toast error' : 'merchant-toast';
  merchantToast.hidden = !message;
  if (message) {
    window.setTimeout(() => { merchantToast.hidden = true; }, 3500);
  }
}

function setBusy(value) {
  busy = value;
  // 保持输入框可继续打字，支持买家拆条补发或中断重发
  accountSelect.disabled = value;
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
        if (res.merchant) renderMerchantState(res.merchant);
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
      if (res.merchant) renderMerchantState(res.merchant);
      showMerchantToast(
        rating === 'down'
          ? '已捕获 Bad Case，可在【进化评测】标签页起草纠偏经验或沉淀 Eval 用例！'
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
  accountSelect.replaceChildren();
  for (const user of state.users) {
    const option = document.createElement('option');
    option.value = user.id;
    option.textContent = `${user.name} · ${user.tier} (${user.id})`;
    accountSelect.append(option);
  }
  accountSelect.value = state.user.id;
  currentHandoffUserId = state.user.id;
  updateHandoffHeader(state.handoff);
  renderFullHistory(state.messages, state.has_more, state.next_before_id);
  accountSelect.disabled = false;
}

// ---------- 商家后台渲染（严格用 textContent，零 XSS） ----------

function renderApprovals(items) {
  approvalsList.replaceChildren();
  if (!items || items.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = '当前暂无待审或历史审批单。\n在左侧申请退款或价保后，将实时出现在这里。';
    approvalsList.append(empty);
    return;
  }

  for (const apr of items) {
    const card = document.createElement('div');
    card.className = apr.status === 'PENDING' ? 'card-item pending' : 'card-item';

    const top = document.createElement('div');
    top.className = 'card-top';
    const title = document.createElement('span');
    title.className = 'card-title';
    title.textContent = `${apr.order_id || '无订单'} · ¥${Number(apr.computed_amount || 0).toFixed(2)}`;
    const pill = document.createElement('span');
    pill.className = `status-pill ${apr.status}`;
    pill.textContent = apr.status === 'PENDING' ? '待审批' : (apr.status === 'APPROVED' ? '已批准' : '已拒绝');
    top.append(title, pill);

    const meta = document.createElement('div');
    meta.className = 'meta-line';
    meta.textContent = `单号 ${apr.approval_id} | 买家 ${apr.user_id} | 工具 ${apr.tool_name}`;

    const audit = document.createElement('div');
    audit.className = 'audit-box';
    audit.textContent = `审计原因：${apr.audit_reason}`;

    card.append(top, meta, audit);

    if (apr.status === 'PENDING') {
      const noteInput = document.createElement('input');
      noteInput.type = 'text';
      noteInput.className = 'note-input';
      noteInput.placeholder = '可选：填写专员备注（将同步给买家）';

      const btnRow = document.createElement('div');
      btnRow.className = 'btn-row';

      const okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'approve-btn';
      okBtn.textContent = '✓ 批准执行';
      okBtn.addEventListener('click', () => handleResolveApproval(apr.approval_id, true, noteInput.value));

      const noBtn = document.createElement('button');
      noBtn.type = 'button';
      noBtn.className = 'reject-btn';
      noBtn.textContent = '✕ 拒绝申请';
      noBtn.addEventListener('click', () => handleResolveApproval(apr.approval_id, false, noteInput.value));

      btnRow.append(okBtn, noBtn);
      card.append(noteInput, btnRow);
    } else if (apr.decision_note) {
      const noteLine = document.createElement('div');
      noteLine.className = 'meta-line';
      noteLine.textContent = `处理备注：${apr.decision_note}`;
      card.append(noteLine);
    }

    approvalsList.append(card);
  }
}

function renderTrajectories(items) {
  trajectoriesList.replaceChildren();
  if (!items || items.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = '暂无执行轨迹记录。\n发送一条对话后，这里将展示工具调用、风控事件、Cache 命中率与成本。';
    trajectoriesList.append(empty);
    return;
  }

  for (const rec of items) {
    const card = document.createElement('div');
    card.className = 'card-item';

    const top = document.createElement('div');
    top.className = 'card-top';
    const title = document.createElement('span');
    title.className = 'card-title';
    title.textContent = `${rec.user_id} · ${(rec.user_input || '').slice(0, 22)}`;
    const cost = document.createElement('span');
    cost.className = 'meta-line';
    cost.textContent = `${rec.latency_ms}ms · ¥${Number(rec.cost_cny || 0).toFixed(5)}`;
    top.append(title, cost);

    const meta = document.createElement('div');
    meta.className = 'meta-line';
    const cachePct = Math.round(Number(rec.cache_hit_rate || 0) * 100);
    meta.textContent = `Tokens: in=${rec.prompt_tokens} (Cache ${cachePct}%) / out=${rec.completion_tokens}`;

    const tags = document.createElement('div');
    tags.className = 'traj-tags';
    const toolSteps = (rec.steps || []).filter(s => s.type === 'tool');
    if (toolSteps.length === 0) {
      const t = document.createElement('span');
      t.className = 'traj-tag';
      t.textContent = '纯对话回复（无工具）';
      tags.append(t);
    } else {
      for (const s of toolSteps) {
        const t = document.createElement('span');
        const action = s.guardrail_action || 'ALLOW';
        t.className = action === 'REQUIRE_APPROVAL' ? 'traj-tag warn' : (action === 'DENY' ? 'traj-tag deny' : 'traj-tag');
        t.textContent = `${s.tool_name} [${action}]`;
        tags.append(t);
      }
    }

    const flagBtn = document.createElement('button');
    flagBtn.type = 'button';
    flagBtn.className = 'mini-action-btn';
    flagBtn.textContent = '👎 标为 Bad Case';
    flagBtn.addEventListener('click', async () => {
      try {
        const res = await request('/api/feedback', {
          method: 'POST',
          body: JSON.stringify({
            user_id: rec.user_id,
            rating: 'down',
            reason: '商家巡检轨迹发现答复待改进',
            user_input: rec.user_input || '',
            assistant_reply: rec.final_reply || '',
            tool_trace: toolSteps,
          }),
        });
        if (res.merchant) renderMerchantState(res.merchant);
        showMerchantToast('已将该条轨迹收入【进化评测】Bad Case 队列！');
      } catch (err) {
        showMerchantToast(err.message, true);
      }
    });

    card.append(top, meta, tags, flagBtn);
    trajectoriesList.append(card);
  }
}

function renderEvolutionPanel(evo) {
  if (!evolutionPanel) return;
  evolutionPanel.replaceChildren();
  const roi = (evo && evo.roi_metrics) || {};
  const openBad = Number(roi.open_bad_cases || 0);
  if (badcaseBadge) {
    badcaseBadge.textContent = String(openBad);
    badcaseBadge.hidden = openBad === 0;
  }

  // 1. 业务级 ROI 与飞轮指标卡
  const roiGrid = document.createElement('div');
  roiGrid.className = 'roi-grid';
  const roiItems = [
    ['买家好评率 CSAT', `${Math.round(Number(roi.csat_rate || 1) * 100)}% (${roi.up_count || 0}👍/${roi.down_count || 0}👎)`],
    ['护栏已拦高危资金', `¥${Number(roi.blocked_loss_cny || 0).toFixed(2)}`],
    ['纠偏经验避坑命中', `${roi.total_lesson_hits || 0} 次 (${roi.published_lessons || 0} 条生效)`],
    ['线上沉淀 Eval 用例', `${roi.online_eval_count || 0} 条回归用例`],
  ];
  for (const [label, val] of roiItems) {
    const box = document.createElement('div');
    box.className = 'roi-box';
    const sm = document.createElement('small'); sm.textContent = label;
    const st = document.createElement('strong'); st.textContent = val;
    box.append(sm, st);
    roiGrid.append(box);
  }
  evolutionPanel.append(roiGrid);

  // 2. 线上 Bad Case 队列
  const badTitle = document.createElement('div');
  badTitle.className = 'section-label';
  badTitle.textContent = '线上 Bad Case 队列（点 👎 自动捕错）';
  evolutionPanel.append(badTitle);

  const badCases = ((evo && evo.feedback_cases) || []).filter(f => f.rating === 'down');
  if (badCases.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = '暂无 Bad Case。\n在左侧任意客服回复下方点击【👎 需改进】，或从轨迹日志标错，即可触发自进化闭环。';
    evolutionPanel.append(empty);
  } else {
    for (const fb of badCases) {
      const card = document.createElement('div');
      card.className = fb.status === 'OPEN' ? 'card-item pending' : 'card-item';

      const top = document.createElement('div');
      top.className = 'card-top';
      const t = document.createElement('span');
      t.className = 'card-title';
      t.textContent = `${fb.case_id} · 买家 ${fb.user_id}`;
      const pill = document.createElement('span');
      pill.className = `status-pill ${fb.status === 'RESOLVED' ? 'APPROVED' : 'PENDING'}`;
      pill.textContent = fb.status === 'RESOLVED' ? '已进化解决' : (fb.status === 'LESSON_DRAFTED' ? '已起草待审' : '待处理');
      top.append(t, pill);

      const qLine = document.createElement('div');
      qLine.className = 'meta-line';
      qLine.textContent = `原提问：${(fb.user_input || '').slice(0, 60)}`;

      const rBox = document.createElement('div');
      rBox.className = 'audit-box';
      rBox.textContent = `反馈原因：${fb.reason || '未填写（需商家复核）'}${fb.exported_eval_id ? `\n已沉淀回归用例：${fb.exported_eval_id}` : ''}`;
      rBox.style.whiteSpace = 'pre-wrap';

      const btnRow = document.createElement('div');
      btnRow.className = 'btn-row';

      const draftBtn = document.createElement('button');
      draftBtn.type = 'button';
      draftBtn.className = 'approve-btn';
      draftBtn.textContent = '✨ AI 起草纠偏经验';
      draftBtn.addEventListener('click', async () => {
        draftBtn.disabled = true;
        draftBtn.textContent = '正在提炼纠偏经验…';
        try {
          const res = await request('/api/merchant/evolution/draft', {
            method: 'POST',
            body: JSON.stringify({ case_id: fb.case_id }),
          });
          if (res.merchant) renderMerchantState(res.merchant);
          showMerchantToast(`已生成待审纠偏经验 ${res.lesson.lesson_id}，请审核后发布生效！`);
        } catch (err) {
          showMerchantToast(err.message, true);
        } finally {
          draftBtn.disabled = false;
        }
      });

      const exportBtn = document.createElement('button');
      exportBtn.type = 'button';
      exportBtn.className = 'mini-action-btn';
      exportBtn.textContent = fb.exported_eval_id ? `↻ 更新 ${fb.exported_eval_id}` : '🧪 沉淀为 Eval 用例';
      exportBtn.addEventListener('click', async () => {
        exportBtn.disabled = true;
        try {
          const res = await request('/api/merchant/evolution/export-eval', {
            method: 'POST',
            body: JSON.stringify({ case_id: fb.case_id }),
          });
          if (res.merchant) renderMerchantState(res.merchant);
          const cov = (res.exported.covered_by_lessons || []).length;
          showMerchantToast(`已沉淀回归用例 ${res.exported.eval_id} 并通过结构校验（当前已发布经验命中 ${cov} 条）`);
        } catch (err) {
          showMerchantToast(err.message, true);
        } finally {
          exportBtn.disabled = false;
        }
      });

      btnRow.append(draftBtn, exportBtn);
      card.append(top, qLine, rBox, btnRow);
      evolutionPanel.append(card);
    }
  }

  // 3. 受控纠偏经验库（审核发布 / 停用回滚 / 避坑命中统计）
  const lsnTitle = document.createElement('div');
  lsnTitle.className = 'section-label';
  lsnTitle.textContent = '受控纠偏经验库（按需检索注入，不改静态 Prompt）';
  evolutionPanel.append(lsnTitle);

  const lessons = (evo && evo.lessons) || [];
  if (lessons.length === 0) {
    const empty2 = document.createElement('p');
    empty2.className = 'empty-state';
    empty2.textContent = '暂无纠偏经验。点击上方【AI 起草纠偏经验】后审核发布，下一轮相似问题即可立即改对。';
    evolutionPanel.append(empty2);
  } else {
    for (const lsn of lessons) {
      const card = document.createElement('div');
      card.className = lsn.status === 'PENDING_REVIEW' ? 'card-item pending' : 'card-item';

      const top = document.createElement('div');
      top.className = 'card-top';
      const title = document.createElement('span');
      title.className = 'card-title';
      title.textContent = `${lsn.lesson_id} · ${lsn.title}`;
      const pill = document.createElement('span');
      pill.className = `status-pill ${lsn.status === 'PUBLISHED' ? 'APPROVED' : (lsn.status === 'PENDING_REVIEW' ? 'PENDING' : 'REJECTED')}`;
      pill.textContent = lsn.status === 'PUBLISHED'
        ? `已生效 · 命中 ${lsn.hit_count || 0} 次`
        : (lsn.status === 'PENDING_REVIEW' ? '待审核' : '已停用/回滚');
      top.append(title, pill);
      card.append(top);

      if (lsn.status === 'PENDING_REVIEW') {
        const kwInput = document.createElement('input');
        kwInput.type = 'text';
        kwInput.className = 'lesson-edit-input';
        kwInput.value = lsn.trigger_keywords || '';
        kwInput.placeholder = '触发关键词（空格分隔）';

        const guideInput = document.createElement('textarea');
        guideInput.rows = 2;
        guideInput.className = 'lesson-edit-input';
        guideInput.value = lsn.correct_guidance || '';
        guideInput.placeholder = '正确处理规范（审核通过后按需注入模型）';

        const btnRow = document.createElement('div');
        btnRow.className = 'btn-row';
        const pubBtn = document.createElement('button');
        pubBtn.type = 'button';
        pubBtn.className = 'approve-btn';
        pubBtn.textContent = '✓ 安全校验并发布生效';
        pubBtn.addEventListener('click', async () => {
          try {
            const res = await request('/api/merchant/evolution/publish', {
              method: 'POST',
              body: JSON.stringify({
                lesson_id: lsn.lesson_id,
                trigger_keywords: kwInput.value.trim(),
                correct_guidance: guideInput.value.trim(),
              }),
            });
            if (res.merchant) renderMerchantState(res.merchant);
            showMerchantToast(`纠偏经验 ${lsn.lesson_id} 已通过安全门禁并上线生效！`);
          } catch (err) {
            showMerchantToast(err.message, true);
          }
        });

        const rejBtn = document.createElement('button');
        rejBtn.type = 'button';
        rejBtn.className = 'reject-btn';
        rejBtn.textContent = '拒绝';
        rejBtn.addEventListener('click', async () => {
          try {
            const res = await request('/api/merchant/evolution/status', {
              method: 'POST',
              body: JSON.stringify({ lesson_id: lsn.lesson_id, status: 'REJECTED' }),
            });
            if (res.merchant) renderMerchantState(res.merchant);
          } catch (err) {
            showMerchantToast(err.message, true);
          }
        });

        btnRow.append(pubBtn, rejBtn);
        card.append(kwInput, guideInput, btnRow);
      } else {
        const kwLine = document.createElement('div');
        kwLine.className = 'meta-line';
        kwLine.textContent = `触发词：${lsn.trigger_keywords}`;
        const guideBox = document.createElement('div');
        guideBox.className = 'audit-box';
        guideBox.textContent = `规范：${lsn.correct_guidance}${lsn.avoid_pattern ? `\n避免：${lsn.avoid_pattern}` : ''}`;
        guideBox.style.whiteSpace = 'pre-wrap';

        const toggleBtn = document.createElement('button');
        toggleBtn.type = 'button';
        toggleBtn.className = lsn.status === 'PUBLISHED' ? 'reject-btn' : 'approve-btn';
        toggleBtn.textContent = lsn.status === 'PUBLISHED' ? '停用回滚' : '重新启用';
        toggleBtn.addEventListener('click', async () => {
          try {
            const nextStatus = lsn.status === 'PUBLISHED' ? 'DISABLED' : 'PUBLISHED';
            const res = await request('/api/merchant/evolution/status', {
              method: 'POST',
              body: JSON.stringify({ lesson_id: lsn.lesson_id, status: nextStatus }),
            });
            if (res.merchant) renderMerchantState(res.merchant);
            showMerchantToast(nextStatus === 'DISABLED' ? `已回滚停用 ${lsn.lesson_id}` : `已重新启用 ${lsn.lesson_id}`);
          } catch (err) {
            showMerchantToast(err.message, true);
          }
        });
        card.append(kwLine, guideBox, toggleBtn);
      }

      evolutionPanel.append(card);
    }
  }
}

function renderMemoryOverview(overview) {
  if (!memoryPanel) return;
  memoryPanel.replaceChildren();
  if (!overview) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = '暂无记忆与画像数据。';
    memoryPanel.append(empty);
    return;
  }

  const profile = overview.profile || {};
  const hard = profile.hard_facts || {};
  const soft = profile.soft_preferences || [];
  const sess = overview.session_memory || {};
  const stats = overview.context_stats || {};

  // 卡片 1：滚动压缩与上下文窗口状态
  const compCard = document.createElement('div');
  compCard.className = 'card-item';
  const compTop = document.createElement('div');
  compTop.className = 'card-top';
  const compTitle = document.createElement('span');
  compTitle.className = 'card-title';
  compTitle.textContent = `滚动压缩与上下文（${overview.user_id || ''}）`;
  const compBadge = document.createElement('span');
  compBadge.className = sess.compaction_count > 0 ? 'status-pill APPROVED' : 'status-pill PENDING';
  compBadge.textContent = `已压缩 ${sess.compaction_count || 0} 次`;
  compTop.append(compTitle, compBadge);

  const compMeta = document.createElement('div');
  compMeta.className = 'meta-line';
  const estTok = stats.estimated_tokens != null ? `${stats.estimated_tokens} / ${overview.high_watermark_tokens || 6000} tok` : '待对话';
  compMeta.textContent = `估算窗口：${estTok} ｜ 游标：${sess.compacted_before_idx || 0} ｜ 活跃消息：${sess.active_messages || 0}/${sess.total_messages || 0}`;

  const summaryBox = document.createElement('div');
  summaryBox.className = 'audit-box';
  summaryBox.style.whiteSpace = 'pre-wrap';
  summaryBox.textContent = sess.summary
    ? sess.summary
    : '当前未超过高水位阈值，暂未触发历史滚动压缩（近期对话原文完整保留，超过2轮的旧工具 JSON 会自动 0ms 折叠）。';

  compCard.append(compTop, compMeta, summaryBox);

  // 卡片 2：长期用户画像（硬事实 SQL 0 LLM + 软偏好 2 小时定时 Cron 批处理）
  const profCard = document.createElement('div');
  profCard.className = 'card-item';
  const profTop = document.createElement('div');
  profTop.className = 'card-top';
  const profTitle = document.createElement('span');
  profTitle.className = 'card-title';
  profTitle.textContent = '长期用户画像（2h Cron 批处理）';
  const cron = overview.profile_cron || {};
  const pendingNew = Number(overview.unprofiled_count || 0);
  const profPill = document.createElement('span');
  profPill.className = pendingNew > 0 ? 'traj-tag warn' : 'traj-tag';
  profPill.textContent = pendingNew > 0 ? `待归档新消息 ${pendingNew} 条` : '无新增历史（将跳过）';
  profTop.append(profTitle, profPill);

  const cronLine = document.createElement('div');
  cronLine.className = 'meta-line';
  cronLine.textContent = `Cron: ${cron.cron_expression || '0 */2 * * *'}（每2小时）｜ 上次：${cron.last_run_at || '尚未运行'} ｜ 下次：${cron.next_run_at || '-'}`;

  const hardLine1 = document.createElement('div');
  hardLine1.className = 'meta-line';
  hardLine1.textContent = `硬事实（SQL 0 LLM）：${hard.vip_level || '-'} ｜ 地址：${hard.default_address || '暂无'}`;

  const hardLine2 = document.createElement('div');
  hardLine2.className = 'meta-line';
  const owned = (hard.owned_products || []).join('、') || '暂无';
  hardLine2.textContent = `历史已购：${owned}`;

  const softBox = document.createElement('div');
  softBox.className = 'audit-box';
  softBox.textContent = soft.length > 0
    ? `软偏好（2h Cron 增量提取）：\n${soft.map((s, i) => `${i + 1}. ${s}`).join('\n')}`
    : '软偏好（每 2 小时 Cron 批处理，无新历史自动跳过）：暂无稳定长期偏好记录。';
  softBox.style.whiteSpace = 'pre-wrap';

  const runCronBtn = document.createElement('button');
  runCronBtn.type = 'button';
  runCronBtn.className = 'primary-btn';
  runCronBtn.textContent = '⏱ 立即执行一次画像 Cron 批处理';
  runCronBtn.addEventListener('click', async () => {
    runCronBtn.disabled = true;
    runCronBtn.textContent = '正在扫描新增归档历史…';
    try {
      const res = await request('/api/merchant/profile-cron/run', { method: 'POST', body: '{}' });
      renderMerchantState(res.merchant);
      const r = res.report || {};
      showMerchantToast(
        `Cron 完成：更新 ${(r.updated_users || []).length} 人 / 无变化 ${(r.unchanged_users || []).length} 人 / 无新历史跳过 ${(r.skipped_users || []).length} 人`
      );
    } catch (err) {
      showMerchantToast(err.message, true);
    } finally {
      runCronBtn.disabled = false;
      runCronBtn.textContent = '⏱ 立即执行一次画像 Cron 批处理';
    }
  });

  profCard.append(profTop, cronLine, hardLine1, hardLine2, softBox, runCronBtn);
  memoryPanel.append(compCard, profCard);

  // 卡片 3：生产容灾与熔断状态
  const resStatus = overview.resilience_status || null;
  if (resStatus) {
    const resCard = document.createElement('div');
    resCard.className = 'card-item';
    const resTop = document.createElement('div');
    resTop.className = 'card-top';
    const resTitle = document.createElement('span');
    resTitle.className = 'card-title';
    resTitle.textContent = '生产容灾与熔断状态';
    const llm = resStatus.llm || {};
    const circuit = llm.circuit || {};
    const stateStr = circuit.state || 'CLOSED';
    const resBadge = document.createElement('span');
    resBadge.className = stateStr === 'CLOSED' ? 'status-pill APPROVED' : 'status-pill REJECTED';
    resBadge.textContent = stateStr === 'CLOSED' ? '主链路健康' : `熔断(${stateStr})`;
    resTop.append(resTitle, resBadge);

    const cnt = resStatus.resilience_counts || {};
    const line1 = document.createElement('div');
    line1.className = 'meta-line';
    line1.textContent = `主模型：${llm.primary_model || '-'} ｜ 热备：${llm.fallback_configured ? llm.fallback_model : '未配置（L3自动转人工兜底）'}`;
    const line2 = document.createElement('div');
    line2.className = 'meta-line';
    line2.textContent = `重试 ${cnt.llm_retries || 0} 次 ｜ 热切 ${cnt.llm_fallbacks || 0} 次 ｜ 降级抢救 ${cnt.degraded_turns || 0} 次 ｜ 超窗自救 ${cnt.overflow_recoveries || 0} 次`;
    resCard.append(resTop, line1, line2);
    memoryPanel.append(resCard);
  }
}

function renderHandoffOverview(overview) {
  if (!overview || !handoffQueueList) return;
  const openCnt = Number(overview.open_escalations_count || 0);
  if (handoffBadge) {
    handoffBadge.textContent = String(openCnt);
    handoffBadge.hidden = openCnt === 0;
  }

  const cur = overview.current_handoff || {};
  currentHandoffUserId = overview.current_user_id || currentHandoffUserId;
  const isHuman = cur.mode === 'HUMAN_ASSIGNED';
  updateHandoffHeader(cur);

  if (handoffCurrentTitle) {
    handoffCurrentTitle.textContent = `当前会话：${currentHandoffUserId}${cur.active_ticket_id ? ` · ${cur.active_ticket_id}` : ''}`;
  }
  if (handoffSentimentPill) {
    const lvl = cur.sentiment_level || 'normal';
    handoffSentimentPill.className = `sentiment-pill ${lvl}`;
    handoffSentimentPill.textContent = lvl === 'high' ? '⚠ 高情绪预警' : (lvl === 'elevated' ? '情绪升温' : '情绪正常');
  }
  if (handoffModeDesc) {
    handoffModeDesc.textContent = isHuman
      ? `人工专员（${cur.agent_name || '售后专员·小陈'}）已接管，AI 已彻底静默。在下方直接输入即可回复左侧买家：`
      : '当前由 AI 自动接待。点击下方按钮或工单可随时接入人工对话：';
  }
  if (handoffTakeoverActions) handoffTakeoverActions.hidden = isHuman;
  if (handoffReplyPanel) handoffReplyPanel.hidden = !isHuman;

  handoffQueueList.replaceChildren();
  const queue = overview.escalation_queue || [];
  if (queue.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = '暂无人工升级工单（ESC-*）。\n买家要求转人工、物流破损或质量故障升级后，工单将实时出现在这里。';
    handoffQueueList.append(empty);
    return;
  }

  for (const item of queue) {
    const card = document.createElement('div');
    card.className = item.status === '待处理' ? 'card-item pending' : 'card-item';

    const top = document.createElement('div');
    top.className = 'card-top';
    const title = document.createElement('span');
    title.className = 'card-title';
    title.textContent = `${item.ticket_id} · ${item.user_name} (${item.user_id})`;
    const pill = document.createElement('span');
    pill.className = `status-pill ${item.status === '已完结' ? 'APPROVED' : 'PENDING'}`;
    pill.textContent = item.handoff_mode === 'HUMAN_ASSIGNED' ? '人工处理中' : item.status;
    top.append(title, pill);

    const meta = document.createElement('div');
    meta.className = 'meta-line';
    const emoTag = item.sentiment_level === 'high' ? ' ｜ ⚠ 高情绪预警' : '';
    meta.textContent = `关联订单：${item.order_id || '无'} ｜ 创建时间：${item.created_at}${emoTag}`;

    const box = document.createElement('div');
    box.className = 'audit-box';
    const rawSummary = String(item.summary || '').trim();
    const parts = rawSummary.split(/\s*\|\s*(?:转人工原因|建议处理方案)[：:]\s*/);
    const issueRaw = parts[0].replace(/^问题[：:]\s*/, '').trim();
    const reasonRaw = (parts[1] || '').replace(/\s*\|\s*人工结案[：:].*$/, '').trim();
    const issueText = issueRaw.length > 48 ? `${issueRaw.slice(0, 48)}…` : issueRaw;
    const reasonText = reasonRaw.length > 48 ? `${reasonRaw.slice(0, 48)}…` : reasonRaw;
    box.style.whiteSpace = 'pre-wrap';
    box.textContent = reasonText
      ? `问题：${issueText}\n转人工原因：${reasonText}`
      : `问题：${issueText}`;

    card.append(top, meta, box);

    if (item.status === '待处理') {
      const btnRow = document.createElement('div');
      btnRow.className = 'btn-row';
      if (item.handoff_mode === 'HUMAN_ASSIGNED') {
        if (item.user_id !== currentHandoffUserId) {
          const swBtn = document.createElement('button');
          swBtn.type = 'button';
          swBtn.className = 'mini-action-btn';
          swBtn.textContent = `切到 ${item.user_name} 聊天`;
          swBtn.addEventListener('click', () => switchBuyerAccount(item.user_id));
          btnRow.append(swBtn);
        }
        const doneBtn = document.createElement('button');
        doneBtn.type = 'button';
        doneBtn.className = 'approve-btn';
        doneBtn.textContent = `✓ 完结 ${item.ticket_id} 并交还 AI`;
        doneBtn.addEventListener('click', () =>
          handleReleaseHandoff(item.user_id, item.ticket_id, '专员已处理完毕')
        );
        btnRow.append(doneBtn);
      } else {
        const takeBtn = document.createElement('button');
        takeBtn.type = 'button';
        takeBtn.className = 'approve-btn';
        takeBtn.textContent = `👨‍💼 接入处理 ${item.ticket_id}`;
        takeBtn.addEventListener('click', () => handleTakeoverHandoff(item.user_id, item.ticket_id));
        const quickCloseBtn = document.createElement('button');
        quickCloseBtn.type = 'button';
        quickCloseBtn.className = 'mini-action-btn';
        quickCloseBtn.textContent = '直接结案';
        quickCloseBtn.addEventListener('click', () =>
          handleReleaseHandoff(item.user_id, item.ticket_id, '工单已核实结案')
        );
        btnRow.append(takeBtn, quickCloseBtn);
      }
      card.append(btnRow);
    }
    handoffQueueList.append(card);
  }
}

function renderEvidenceUploads(items) {
  if (!handoffEvidenceList) return;
  handoffEvidenceList.replaceChildren();
  const list = items || [];
  if (list.length === 0) {
    const empty = document.createElement('p');
    empty.className = 'empty-state';
    empty.textContent = '暂无买家上传的图片凭证。买家点击左侧 📷 上传后，原图缩略图与 VLM 核验结论会同步到这里。';
    handoffEvidenceList.append(empty);
    return;
  }

  for (const item of list) {
    const analysis = item.analysis || {};
    const card = document.createElement('div');
    card.className = analysis.damage_or_defect_detected ? 'card-item pending' : 'card-item';

    const row = document.createElement('div');
    row.className = 'merchant-evidence-row';

    const safeUrl = String(item.image_url || '').startsWith('/api/uploads/') ? item.image_url : '';
    if (safeUrl) {
      const link = document.createElement('a');
      link.href = safeUrl;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      const img = document.createElement('img');
      img.className = 'merchant-evidence-thumb';
      img.src = safeUrl;
      img.alt = item.evidence_id;
      link.append(img);
      row.append(link);
    }

    const body = document.createElement('div');
    body.className = 'merchant-evidence-body';

    const top = document.createElement('div');
    top.className = 'card-top';
    const title = document.createElement('span');
    title.className = 'card-title';
    title.textContent = `${item.evidence_id} · ${item.user_id}${item.order_id ? ` (${item.order_id})` : ''}`;
    const tag = document.createElement('span');
    tag.className = analysis.damage_or_defect_detected ? 'evidence-tag defect' : 'evidence-tag';
    tag.textContent = analysis.evidence_type_label || '图片凭证';
    top.append(title, tag);

    const sum = document.createElement('div');
    sum.className = 'evidence-summary';
    sum.textContent = analysis.summary || '已留档待核验';

    const meta = document.createElement('div');
    meta.className = 'meta-line';
    const modeLabel = String(item.vision_mode || '').startsWith('vlm:') ? item.vision_mode : '原图留档';
    meta.textContent = `${item.created_at} ｜ ${modeLabel}`;

    body.append(top, sum, meta);
    row.append(body);
    card.append(row);
    handoffEvidenceList.append(card);
  }
}

async function switchBuyerAccount(userId) {
  try {
    const state = await request('/api/session', {
      method: 'POST',
      body: JSON.stringify({ user_id: userId }),
    });
    setAccount(state);
    accountSelect.dataset.current = state.user.id;
    await refreshMerchantState();
  } catch (err) {
    showMerchantToast(err.message, true);
  }
}

async function handleTakeoverHandoff(userId, ticketId = '') {
  try {
    // 若点击的是其他买家的工单，先自动切到该买家聊天窗，避免“接入了却在看别人”的困惑
    if (userId && userId !== currentHandoffUserId) {
      await switchBuyerAccount(userId);
    }
    const res = await request('/api/merchant/handoff/takeover', {
      method: 'POST',
      body: JSON.stringify({ user_id: userId, ticket_id: ticketId }),
    });
    if (res.merchant) renderMerchantState(res.merchant);
    showMerchantToast(`已接入 ${userId} 人工对话，AI 已静默！`);
    await pollEvents();
    if (humanReplyInput) humanReplyInput.focus();
  } catch (err) {
    showMerchantToast(err.message, true);
  }
}

async function handleSendHumanReply() {
  if (!humanReplyInput) return;
  const text = humanReplyInput.value.trim();
  if (!text) return;
  humanReplySendBtn.disabled = true;
  try {
    const res = await request('/api/merchant/handoff/reply', {
      method: 'POST',
      body: JSON.stringify({ user_id: currentHandoffUserId, message: text }),
    });
    humanReplyInput.value = '';
    if (res.merchant) renderMerchantState(res.merchant);
    await pollEvents();
  } catch (err) {
    showMerchantToast(err.message, true);
  } finally {
    humanReplySendBtn.disabled = false;
    humanReplyInput.focus();
  }
}

async function handleReleaseHandoff(userId = currentHandoffUserId, ticketId = '', fallbackNote = '') {
  try {
    const inputNote = humanReleaseNote ? humanReleaseNote.value.trim() : '';
    const note = inputNote || fallbackNote;
    const res = await request('/api/merchant/handoff/release', {
      method: 'POST',
      body: JSON.stringify({
        user_id: userId,
        ticket_id: ticketId,
        resolution_note: note,
      }),
    });
    if (humanReleaseNote) humanReleaseNote.value = '';
    if (res.merchant) renderMerchantState(res.merchant);
    showMerchantToast(`已完结工单${ticketId ? ` ${ticketId}` : ''} 并交还 AI 继续服务！`);
    await pollEvents();
  } catch (err) {
    showMerchantToast(err.message, true);
  }
}

if (handoffTakeoverBtn) {
  handoffTakeoverBtn.addEventListener('click', () => handleTakeoverHandoff(currentHandoffUserId));
}
if (humanReplySendBtn) {
  humanReplySendBtn.addEventListener('click', () => handleSendHumanReply());
}
if (humanReplyInput) {
  humanReplyInput.addEventListener('keydown', ev => {
    if (ev.key === 'Enter' && !ev.shiftKey && !ev.isComposing) {
      ev.preventDefault();
      handleSendHumanReply();
    }
  });
}
if (humanReleaseBtn) {
  humanReleaseBtn.addEventListener('click', () => handleReleaseHandoff());
}

function renderMerchantState(data) {
  const pending = Number(data.pending_count || 0);
  kpiPending.textContent = String(pending);
  pendingBadge.textContent = String(pending);
  pendingBadge.hidden = pending === 0;

  const summary = data.telemetry_summary || {};
  kpiTurns.textContent = String(summary.total_turns || 0);
  kpiCache.textContent = `${Math.round(Number(summary.avg_cache_hit_rate || 0) * 100)}%`;
  kpiCost.textContent = `¥${Number(summary.total_cost_cny || 0).toFixed(4)}`;

  if (!configDirty && data.config) {
    cfgRefund.value = data.config.auto_refund_limit;
    cfgPp.value = data.config.auto_price_protection_limit;
    cfgCoupon.value = data.config.auto_coupon_limit;
    cfgHighRisk.checked = Boolean(data.config.high_risk_always_manual);
  }

  renderApprovals(data.approvals);
  renderHandoffOverview(data.handoff_overview);
  renderEvidenceUploads(data.evidence_uploads);
  renderEvolutionPanel(data.evolution);
  renderTrajectories(data.trajectories);
  const memOverview = data.memory_overview ? { ...data.memory_overview, resilience_status: data.resilience_status } : null;
  renderMemoryOverview(memOverview);
}

async function refreshMerchantState() {
  try {
    const data = await request('/api/merchant/state');
    renderMerchantState(data);
  } catch {
    // 后台刷新静默忽略瞬时波动
  }
}

async function handleResolveApproval(approvalId, approve, note) {
  try {
    const res = await request('/api/merchant/approvals/resolve', {
      method: 'POST',
      body: JSON.stringify({ approval_id: approvalId, approve, decision_note: note }),
    });
    renderMerchantState(res.merchant);
    showMerchantToast(approve ? `已批准 ${approvalId}，结果已实时推送给买家！` : `已拒绝 ${approvalId}，已通知买家。`);
    await pollEvents();
  } catch (error) {
    showMerchantToast(error.message, true);
  }
}

// ---------- 0ms 乐观秒发 + 3 个真实时机节点决策（抢占合并 vs 顺接排队） ----------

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
    await refreshMerchantState();
  } catch (err) {
    showError(err.message);
  }
}

async function startStreamTurn(fragments, supersede = false) {
  showError('');
  setBusy(true);
  welcomeEl.hidden = true;

  const message = fragments.map(item => item.text).join('\n');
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
    const response = await fetch('/api/chat/stream', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message, supersede }),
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
          return;
        } else if (eventName === 'error') {
          throw new Error(payload.error || '模型服务暂时不可用，请稍后重试。');
        }
      }
    }

    if (activeTurn !== turn) return;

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
    await refreshMerchantState();
  } catch (error) {
    if (activeTurn !== turn || (error && error.name === 'AbortError')) {
      // 已被时机 1/2a 的新消息抢占合并，静默退出
      return;
    }
    statusEl.remove();
    const isNetworkOrGatewayDrop =
      error instanceof TypeError || /Failed to fetch|维护重启|network/i.test(String(error.message || ''));

    if (turn.streamedText) {
      textEl.textContent = `${turn.streamedText}\n\n（网络波动导致回复中断，请稍后重新发送）`;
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

// ---------- 交互事件绑定 ----------

document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const target = btn.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b === btn));
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === `pane-${target}`));
  });
});

[cfgRefund, cfgPp, cfgCoupon, cfgHighRisk].forEach(el => {
  el.addEventListener('input', () => { configDirty = true; });
  el.addEventListener('change', () => { configDirty = true; });
});

policyForm.addEventListener('submit', async event => {
  event.preventDefault();
  try {
    const res = await request('/api/merchant/config', {
      method: 'POST',
      body: JSON.stringify({
        auto_refund_limit: Number(cfgRefund.value || 0),
        auto_price_protection_limit: Number(cfgPp.value || 0),
        auto_coupon_limit: Number(cfgCoupon.value || 0),
        high_risk_always_manual: cfgHighRisk.checked,
      }),
    });
    configDirty = false;
    renderMerchantState(res.merchant);
    showMerchantToast('策略额度已保存并即时生效！');
  } catch (error) {
    showMerchantToast(error.message, true);
  }
});

refreshMerchantBtn.addEventListener('click', () => {
  configDirty = false;
  refreshMerchantState();
});

resetDemoBtn.addEventListener('click', async () => {
  if (busy) return;
  try {
    const res = await request('/api/merchant/reset', { method: 'POST', body: '{}' });
    configDirty = false;
    renderMerchantState(res.merchant);
    const state = await request('/api/session');
    setAccount(state);
    showMerchantToast('演示数据库、历史记录与策略额度（¥0）已全部重置！');
  } catch (error) {
    showMerchantToast(error.message, true);
  }
});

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
        body: JSON.stringify({ data_url: dataUrl, note }),
      });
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
      if (res.merchant) renderMerchantState(res.merchant);
      showMerchantToast(`已收到图片凭证 ${res.evidence.evidence_id}，原图与核验结论已同步至人工坐席台！`);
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

accountSelect.addEventListener('change', async () => {
  const previous = accountSelect.dataset.current || 'U001';
  showError('');
  setBusy(true);
  try {
    const state = await request('/api/session', { method: 'POST', body: JSON.stringify({ user_id: accountSelect.value }) });
    setAccount(state);
    accountSelect.dataset.current = state.user.id;
    await refreshMerchantState();
  } catch (error) {
    accountSelect.value = previous;
    showError(error.message);
  } finally {
    setBusy(false);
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
    const url = lastId > 0 ? `/api/events?after_id=${encodeURIComponent(lastId)}` : '/api/events';
    const result = await request(url);
    if (result.handoff) {
      updateHandoffHeader(result.handoff);
    }
    const incoming = [...(result.events || []), ...(result.new_messages || [])];
    if (incoming.length > 0 && !busy) {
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

Promise.all([request('/api/session'), request('/api/merchant/state')])
  .then(([state, merchant]) => {
    setAccount(state);
    accountSelect.dataset.current = state.user.id;
    renderMerchantState(merchant);
    window.setInterval(pollEvents, 2000);
    window.setInterval(refreshMerchantState, 4000);
  })
  .catch(error => showError(`连接失败：${error.message}`));

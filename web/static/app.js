const accountSelect = document.querySelector('#account-select');
const topAvatar = document.querySelector('#top-avatar');
const topUser = document.querySelector('#top-user');
const messagesEl = document.querySelector('#messages');
const historyBanner = document.querySelector('#history-banner');
const welcomeEl = document.querySelector('#welcome');
const form = document.querySelector('#chat-form');
const input = document.querySelector('#message-input');
const sendButton = document.querySelector('#send-button');
const errorEl = document.querySelector('#error-message');

// 商家后台 DOM
const kpiPending = document.querySelector('#kpi-pending');
const kpiTurns = document.querySelector('#kpi-turns');
const kpiCache = document.querySelector('#kpi-cache');
const kpiCost = document.querySelector('#kpi-cost');
const pendingBadge = document.querySelector('#pending-badge');
const merchantToast = document.querySelector('#merchant-toast');
const approvalsList = document.querySelector('#approvals-list');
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
  input.disabled = value;
  accountSelect.disabled = value;
  sendButton.disabled = value || !input.value.trim();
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

function createMessageRow(item) {
  const row = document.createElement('div');
  row.className = `message-row ${item.role}`;
  if (item.id != null) row.dataset.msgId = String(item.id);

  const avatar = document.createElement('div');
  avatar.className = 'message-avatar';
  avatar.textContent = item.role === 'assistant' ? '✦' : (topUser.textContent || '我').charAt(0);

  const bubble = document.createElement('div');
  const text = String(item.content || '');
  const isReceipt = item.role === 'assistant' && (text.startsWith('[审批回执]') || text.startsWith('[下单回执]'));
  bubble.className = isReceipt ? 'message-bubble receipt' : 'message-bubble';

  const contentSpan = document.createElement('div');
  contentSpan.className = 'bubble-text';
  contentSpan.textContent = text;
  bubble.append(contentSpan);

  if (item.card && item.card.type === 'order_draft') {
    bubble.append(buildOrderCardElement(item.card));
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

    card.append(top, meta, tags);
    trajectoriesList.append(card);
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

// ---------- SSE 流式发送与渲染 ----------

async function sendStreamingMessage(message) {
  showError('');
  input.value = '';
  input.style.height = 'auto';
  setBusy(true);
  welcomeEl.hidden = true;

  // 1. 立即渲染买家消息气泡 + 客服流式占位气泡
  const tempUserRow = createMessageRow({ role: 'user', content: message });
  const streamRow = createMessageRow({ role: 'assistant', content: '' });
  const bubble = streamRow.querySelector('.message-bubble');
  const textEl = streamRow.querySelector('.bubble-text');

  const statusEl = document.createElement('div');
  statusEl.className = 'stream-status';
  statusEl.textContent = '正在思考与核实…';
  bubble.insertBefore(statusEl, textEl);

  messagesEl.append(tempUserRow, streamRow);
  messagesEl.scrollTop = messagesEl.scrollHeight;

  let streamedText = '';
  let attachedCard = null;
  let finalDone = null;

  try {
    const response = await fetch('/api/chat/stream', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message }),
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
      buffer += decoder.decode(value, { stream: true });

      const frames = buffer.split('\n\n');
      buffer = frames.pop() || '';

      for (const frame of frames) {
        if (!frame.trim()) continue;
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
          statusEl.textContent = payload.text || '正在处理…';
          messagesEl.scrollTop = messagesEl.scrollHeight;
        } else if (eventName === 'delta') {
          statusEl.hidden = true;
          streamedText += payload.text || '';
          textEl.textContent = streamedText;
          messagesEl.scrollTop = messagesEl.scrollHeight;
        } else if (eventName === 'card' && payload.card) {
          attachedCard = payload.card;
        } else if (eventName === 'done') {
          finalDone = payload;
        } else if (eventName === 'error') {
          throw new Error(payload.error || '模型服务暂时不可用，请稍后重试。');
        }
      }
    }

    statusEl.remove();
    if (finalDone && finalDone.user_message && finalDone.assistant_message) {
      tempUserRow.dataset.msgId = String(finalDone.user_message.id);
      streamRow.dataset.msgId = String(finalDone.assistant_message.id);
      textEl.textContent = finalDone.assistant_message.content;
      const finalCard = finalDone.assistant_message.card || attachedCard;
      if (finalCard) {
        bubble.append(buildOrderCardElement(finalCard));
      }
      history.push(finalDone.user_message, finalDone.assistant_message);
      updateHistoryBanner();
      messagesEl.scrollTop = messagesEl.scrollHeight;
    }
    await refreshMerchantState();
  } catch (error) {
    statusEl.remove();
    const isNetworkOrGatewayDrop =
      error instanceof TypeError || /Failed to fetch|维护重启|network/i.test(String(error.message || ''));

    if (streamedText) {
      // 流式已吐出前半段文字后断流：保留已收到内容并给出清晰中断提示，不暴力清空气泡
      textEl.textContent = `${streamedText}\n\n（网络波动导致回复中断，请稍后重新发送）`;
      input.value = message;
    } else {
      tempUserRow.remove();
      streamRow.remove();
      welcomeEl.hidden = history.length > 0;
      input.value = message;
    }
    showError(isNetworkOrGatewayDrop ? '网关维护或网络中断，正在尝试自动重连…' : error.message);
    if (isNetworkOrGatewayDrop) {
      scheduleGatewayReconnect();
    }
  } finally {
    setBusy(false);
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
  if (!message || busy) return;
  sendStreamingMessage(message);
});

input.addEventListener('input', () => {
  sendButton.disabled = busy || !input.value.trim();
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
    const result = await request('/api/events');
    if (result.events && result.events.length > 0 && !busy) {
      welcomeEl.hidden = true;
      for (const evMsg of result.events) {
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

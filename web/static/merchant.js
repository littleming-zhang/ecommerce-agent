import { request as apiRequest, loadIdentity, bindLogout } from './api.js';
const buyerSelect = document.querySelector('#buyer-select');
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
const humanReleaseInternalNote = document.querySelector('#human-release-internal-note');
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
const cfgReturnDays = document.querySelector('#cfg-return-days');
const cfgPromoThreshold = document.querySelector('#cfg-promo-threshold');
const cfgPromoDiscount = document.querySelector('#cfg-promo-discount');
const refreshMerchantBtn = document.querySelector('#refresh-merchant-btn');
const resetDemoBtn = document.querySelector('#reset-demo-btn');

let configDirty = false;
let currentHandoffUserId = 'U001';
function showMerchantToast(message, isError = false) {
  merchantToast.textContent = message || '';
  merchantToast.className = isError ? 'merchant-toast error' : 'merchant-toast';
  merchantToast.hidden = !message;
  if (message) {
    window.setTimeout(() => { merchantToast.hidden = true; }, 3500);
  }
}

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
    if (apr.internal_note) {
      const internalNote = document.createElement('div');
      internalNote.className = 'audit-box';
      internalNote.textContent = `内部备注：${apr.internal_note}`;
      card.append(internalNote);
    }

    if (apr.status === 'PENDING') {
      const noteInput = document.createElement('input');
      noteInput.type = 'text';
      noteInput.className = 'note-input';
      noteInput.placeholder = '可选：填写专员备注（将同步给买家）';
      const internalInput = document.createElement('input');
      internalInput.type = 'text';
      internalInput.className = 'note-input';
      internalInput.placeholder = '内部审批备注（买家及客服模型不可见）';

      const btnRow = document.createElement('div');
      btnRow.className = 'btn-row';

      const okBtn = document.createElement('button');
      okBtn.type = 'button';
      okBtn.className = 'approve-btn';
      okBtn.textContent = '✓ 批准执行';
      okBtn.addEventListener('click', () => handleResolveApproval(apr.approval_id, true, noteInput.value, internalInput.value));

      const noBtn = document.createElement('button');
      noBtn.type = 'button';
      noBtn.className = 'reject-btn';
      noBtn.textContent = '✕ 拒绝申请';
      noBtn.addEventListener('click', () => handleResolveApproval(apr.approval_id, false, noteInput.value, internalInput.value));

      btnRow.append(okBtn, noBtn);
      card.append(noteInput, internalInput, btnRow);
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
        const res = await request('/api/merchant/feedback', {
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
    const line3 = document.createElement('div');
    line3.className = 'meta-line';
    line3.textContent = `LoopGuard：去重拦截 ${cnt.duplicate_calls_blocked || 0} 次 ｜ 防震荡截停 ${cnt.oscillations_stopped || 0} 次 ｜ 死循环熔断 ${cnt.tool_loops_broken || 0} 次`;
    resCard.append(resTop, line1, line2, line3);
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
      ? `人工专员（${cur.agent_name || '售后专员·小陈'}）已接管，AI 已彻底静默。在下方直接输入即可回复当前买家：`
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
    empty.textContent = '暂无买家上传的图片凭证。买家上传图片后，原图缩略图与 VLM 核验结论会同步到这里。';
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
  currentHandoffUserId = userId;
  buyerSelect.value = userId;
  await refreshMerchantState();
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
        internal_note: humanReleaseInternalNote ? humanReleaseInternalNote.value.trim() : '',
      }),
    });
    if (humanReleaseNote) humanReleaseNote.value = '';
    if (humanReleaseInternalNote) humanReleaseInternalNote.value = '';
    if (res.merchant) renderMerchantState(res.merchant);
    showMerchantToast(`已完结工单${ticketId ? ` ${ticketId}` : ''} 并交还 AI 继续服务！`);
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
  if (!data) return;
  buyerSelect.replaceChildren(...(data.users || []).map(user => {
    const option = document.createElement('option');
    option.value = user.id;
    option.textContent = `${user.name} (${user.id})`;
    return option;
  }));
  buyerSelect.value = currentHandoffUserId;
  const transcript = document.querySelector('#merchant-conversation');
  transcript.replaceChildren(...(data.handoff_overview?.recent_chat || []).map(message => {
    const row = document.createElement('p');
    row.textContent = `${message.role === 'user' ? '买家' : '客服'}：${message.content || ''}`;
    return row;
  }));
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
    cfgReturnDays.value = data.config.return_window_days;
    cfgPromoThreshold.value = data.config.promo_threshold;
    cfgPromoDiscount.value = data.config.promo_discount;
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

async function handleResolveApproval(approvalId, approve, note, internalNote = '') {
  try {
    const res = await request('/api/merchant/approvals/resolve', {
      method: 'POST',
      body: JSON.stringify({ approval_id: approvalId, approve, decision_note: note, internal_note: internalNote }),
    });
    renderMerchantState(res.merchant);
    showMerchantToast(approve ? `已批准 ${approvalId}，结果已实时推送给买家！` : `已拒绝 ${approvalId}，已通知买家。`);
  } catch (error) {
    showMerchantToast(error.message, true);
  }
}

document.querySelectorAll('.tab-btn').forEach(btn => {
  btn.addEventListener('click', () => {
    const target = btn.dataset.tab;
    document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b === btn));
    document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === `pane-${target}`));
  });
});

[cfgRefund, cfgPp, cfgCoupon, cfgHighRisk, cfgReturnDays, cfgPromoThreshold, cfgPromoDiscount].forEach(el => {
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
        return_window_days: Number(cfgReturnDays.value),
        promo_threshold: Number(cfgPromoThreshold.value),
        promo_discount: Number(cfgPromoDiscount.value),
      }),
    });
    configDirty = false;
    renderMerchantState(res.merchant);
    showMerchantToast('策略额度已保存并即时生效！');
  } catch (error) {
    showMerchantToast(error.message, true);
  }
});

const catalogFile = document.querySelector('#catalog-file');
const pdfFile = document.querySelector('#pdf-file');
const catalogPublish = document.querySelector('#catalog-publish');
const pdfPublish = document.querySelector('#pdf-publish');
const catalogResult = document.querySelector('#catalog-result');
const pdfResult = document.querySelector('#pdf-result');
let catalogPayload = null;
let pdfPayload = null;
function readFileDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ''));
    reader.onerror = () => reject(new Error('文件读取失败'));
    reader.readAsDataURL(file);
  });
}
catalogFile.addEventListener('change', () => { catalogPayload = null; catalogPublish.disabled = true; catalogResult.textContent = ''; });
pdfFile.addEventListener('change', () => { pdfPayload = null; pdfPublish.disabled = true; pdfResult.textContent = ''; });
document.querySelector('#catalog-preview').addEventListener('click', async () => {
  const file = catalogFile.files?.[0];
  if (!file) { catalogResult.textContent = '请选择 CSV 文件。'; return; }
  if (file.size > 2 * 1024 * 1024) { catalogResult.textContent = 'CSV 不能超过 2 MB。'; return; }
  catalogResult.textContent = '正在校验商品表…';
  try {
    const data_url = await readFileDataUrl(file);
    const result = await request('/api/merchant/import/catalog', { method: 'POST', body: JSON.stringify({ data_url, preview: true }) });
    catalogPayload = { data_url };
    catalogPublish.disabled = false;
    catalogResult.textContent = `已校验 ${result.count} 件商品。\n` + result.sample.map(p => `${p.product_id} · ${p.name} · ¥${p.price}`).join('\n');
  } catch (error) { catalogResult.textContent = error.message; }
});
catalogPublish.addEventListener('click', async () => {
  if (!catalogPayload) return;
  catalogPublish.disabled = true;
  catalogResult.textContent = '正在发布商品表…';
  try {
    const result = await request('/api/merchant/import/catalog', { method: 'POST', body: JSON.stringify(catalogPayload) });
    catalogResult.textContent = `已发布 ${result.count} 件商品，买家现在可以检索和下单。`;
    showMerchantToast('商品表已发布');
  } catch (error) { catalogResult.textContent = error.message; catalogPublish.disabled = false; }
});
document.querySelector('#pdf-preview').addEventListener('click', async () => {
  const file = pdfFile.files?.[0];
  const title = document.querySelector('#pdf-title').value.trim();
  const category = document.querySelector('#pdf-category').value;
  if (!file || !title) { pdfResult.textContent = '请填写标题并选择 PDF。'; return; }
  if (file.size > 8 * 1024 * 1024) { pdfResult.textContent = 'PDF 不能超过 8 MB。'; return; }
  pdfResult.textContent = '正在提取并校验 PDF 页面…';
  try {
    const data_url = await readFileDataUrl(file);
    const result = await request('/api/merchant/import/pdf', { method: 'POST', body: JSON.stringify({ data_url, title, category, preview: true }) });
    pdfPayload = { data_url, title, category };
    pdfPublish.disabled = false;
    pdfResult.textContent = `已提取 ${result.pages} 页。首页预览：\n${result.sample}`;
  } catch (error) { pdfResult.textContent = error.message; }
});
pdfPublish.addEventListener('click', async () => {
  if (!pdfPayload) return;
  pdfPublish.disabled = true;
  pdfResult.textContent = '正在发布公开资料…';
  try {
    const result = await request('/api/merchant/import/pdf', { method: 'POST', body: JSON.stringify(pdfPayload) });
    pdfResult.textContent = `已发布 ${result.pages} 页，资料编号 ${result.doc_id}。`;
    showMerchantToast('公开资料已发布');
  } catch (error) { pdfResult.textContent = error.message; pdfPublish.disabled = false; }
});

refreshMerchantBtn.addEventListener('click', () => {
  configDirty = false;
  refreshMerchantState();
});

resetDemoBtn.addEventListener('click', async () => {
  try {
    const res = await request('/api/merchant/reset', { method: 'POST', body: '{}' });
    configDirty = false;
    renderMerchantState(res.merchant);
    showMerchantToast('演示数据库、历史记录与策略额度（¥0）已全部重置！');
  } catch (error) {
    showMerchantToast(error.message, true);
  }
});


// 商家操作的目标买家只影响工作台视图，不改变商家本人的登录身份。
async function request(path, options = {}) {
  if (path.startsWith('/api/merchant/')) {
    if ((options.method || 'GET') === 'GET') {
      path += `${path.includes('?') ? '&' : '?'}user_id=${encodeURIComponent(currentHandoffUserId)}`;
    } else {
      options = { ...options, body: JSON.stringify({ user_id: currentHandoffUserId, ...JSON.parse(options.body || '{}') }) };
    }
  }
  return apiRequest(path, options);
}

buyerSelect.addEventListener('change', () => switchBuyerAccount(buyerSelect.value));
bindLogout();
loadIdentity('merchant').then(async user => {
  document.querySelector('#top-user').textContent = user.display_name;
  await refreshMerchantState();
  window.setInterval(refreshMerchantState, 4000);
}).catch(error => showMerchantToast(error.message, true));

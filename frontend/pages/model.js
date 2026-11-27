import {can, esc, pollJob} from "../ui.js";
import * as data from "../press-api.js";
import {activeRoll} from "../press-state.js";
import {features} from "../press-codes.js";
import {action, percent} from "../press-utils.js";
import {heading, feedback, wireRoll} from "../components/press-header.js";

function missRows(model) {
  const misses = model.false_negatives ?? model.missed ?? model.misses
    ?? model.holdout_misses ?? model.false_negative_samples ?? [];
  const body = misses.length
    ? `<ul class="miss-list">${misses.map(item => {
      const code = item.mark_code || item.reference_code || item.sample_code;
      const readings = Object.entries(item.features ?? {})
        .map(([key, value]) => `${features[key] ?? key} ${Number(value).toFixed(key === "missing_ticks" ? 0 : 2)}`)
        .join(" · ");
      return `<li><strong>${esc(code)}</strong><b>漏判风险 ${percent(item.risk ?? 0)}</b>
        <small>${esc(readings)}</small></li>`;
    }).join("")}</ul>`
    : '<p class="miss-empty">阈值 0.50 下没有留出漏判；启用前仍请主值确认本页指标。</p>';
  return `<div class="miss-review" data-miss-review data-false-negatives data-review-misses
      data-count="${misses.length}"><h3>留验漏判 ${misses.length} 条</h3>${body}</div>`;
}

function validation(model) {
  const [[tn, fp], [fn, tp]] = model.confusion;
  return `<section class="validation-sheet"><h2>验证样张</h2>
    <div class="model-meter"><b>${model.auc.toFixed(3)}</b><span>ROC AUC</span></div>
    <p>留出 ${model.test_samples} 张 / 共 ${model.samples} 张 · 漏判 ${fn} 张</p>
    <table class="confusion"><caption>阈值 0.50</caption>
      <thead><tr><th></th><th scope="col">判合格</th><th scope="col">判缺陷</th></tr></thead>
      <tbody><tr><th scope="row">实际合格</th><td>${tn}</td><td>${fp}</td></tr>
        <tr><th scope="row">实际缺陷</th><td>${fn}</td><td>${tp}</td></tr></tbody>
    </table>${missRows(model)}</section>`;
}

function activeBanner(active) {
  if (!active) {
    return `<section class="model-status model-status-warning" data-active-model="none"><h2>当前没有获准在用的新版模型</h2>
      <p>拟合结果只会作为候选保留。主值查看留验漏判并启用后，核验页才会按该拟合出分并允许合格留号。</p></section>`;
  }
  return `<section class="model-status model-status-active" data-active-model="${esc(active.signature)}"><h2>当前在用：获准模型</h2>
    <p>样张指纹 <code>${esc(active.signature.slice(0, 18))}</code>
       · ROC AUC ${Number(active.auc).toFixed(3)}
       · 已为 ${active.pending?.length ?? 0} 张在卷待判样签补分</p></section>`;
}

function activationPanel(roll, view, candidate, activeSignature) {
  if (!can("admin")) {
    return '<p class="activation-note">候选版已保留，等待主值查看留验漏判后启用。</p>';
  }
  return `<form data-activate data-activate-model data-model-activation class="activation-panel"
      data-expected-active="${esc(activeSignature ?? "")}"
      data-expected-version="${Number(view.active_version ?? view.version ?? 0)}">
    <label><input type="checkbox" name="reviewed_misses"
      data-ack-misses data-acknowledgement data-review-confirm required>
      我已查看上方留验漏判和混淆矩阵，知道漏判数量，确认启用此候选版。</label>
    <div class="activation-actions">
      <button type="button" data-mark-reviewed>主值已审核漏判</button>
      <button type="submit" data-enable-model data-activation-submit disabled>启用候选版</button>
    </div>
    <p class="hint" data-review-base>审核时在用版：<code>${esc(activeSignature ?? "无（尚未启用）")}</code>
      · 版本 <span data-review-version>${Number(view.active_version ?? view.version ?? 0)}</span></p>
    <p class="hint">提交会带回审核时的在用指纹；若期间在用版已更换，本版将拒绝切换并要求重新审核。</p>
  </form>`;
}

export async function classifier(root) {
  const rolls = await data.rolls();
  const roll = activeRoll(rolls);
  if (!roll) {
    root.innerHTML = "<h1>混淆样张</h1><p>请先准备号卷。</p>";
    return;
  }
  const view = await data.latestModel(roll.code);
  const candidate = view?.candidate ?? view;
  const active = view?.active_model ?? null;
  const activeSignature = view?.active_signature
    ?? (typeof view?.active === "string" ? view.active : null)
    ?? active?.signature
    ?? null;
  const candidateIsActive = Boolean(candidate) && (
    candidate.signature === activeSignature || candidate.active === true || candidate.is_active === true
  );
  const scale = candidate ? Math.max(...candidate.features.map(item => item.score), .01) : 1;
  root.innerHTML = `${heading("混淆样张", "拟合只产生候选版；主值看过留出验证漏判并启用后，才给整卷待判样签出分。", roll, rolls)}
    <div class="evidence-top">${can("operator", "admin") ? '<button data-train>重新拟合</button>' : ""}${feedback}</div>
    ${view ? activeBanner(active) : ""}
    ${candidate ? `<section class="candidate-shell" data-candidate="${esc(candidate.signature)}" data-model-candidate="${esc(candidate.signature)}">
      <div class="candidate-heading"><h2>候选版混淆样张</h2>
        <span class="model-badge ${candidateIsActive ? "is-active" : "is-candidate"}">
          ${candidateIsActive ? "当前在用" : "候选 · 未启用"}</span></div>
      <div class="model-layout">${validation(candidate)}
    <section class="feature-evidence"><h2>特征互信息</h2>
      ${[...candidate.features].sort((a, b) => b.score - a.score).map(item =>
        `<div class="mi-row"><span>${features[item.name]}${item.selected ? " · 入模" : ""}</span>
        <div class="mi-track"><b class="${item.selected ? "selected" : ""}" style="width:${item.score / scale * 100}%"></b></div>
        <strong>${item.score.toFixed(3)}</strong></div>`).join("")}
      <h2>拟合时的待判样签</h2>
      <ol class="ranked-samples">${[...candidate.pending].sort((a, b) => b.risk - a.risk).map(mark =>
        `<li><span>${esc(mark.mark_code)}</span><b>${percent(mark.risk)}</b></li>`).join("") || "<li>拟合时没有待判印记</li>"}</ol>
      <p class="model-hash">样张指纹 <code>${esc(candidate.signature.slice(0, 18))}</code></p></section></div>
      ${candidateIsActive
        ? '<p class="activation-note">该版本已经获准启用；新到样签会按同一次拟合补分。</p>'
        : activationPanel(roll, view, candidate, activeSignature)}
    </section>`
    : '<p class="empty">先对当前号卷的基准样张拟合。新版会先保留为候选，经主值审核漏判后启用。</p>'}`;
  const fit = root.querySelector("[data-train]");
  if (fit) action(fit, async () => {
    const {job_id: job} = await data.fitModel(roll.code);
    return pollJob(job);
  }, root.querySelector("[data-feedback]"), async () => {
    await classifier(root);
    const status = root.querySelector("[data-feedback]");
    status.dataset.tone = "success";
    status.textContent = "拟合完成，已保留为候选版；主值审核留验漏判并启用后才会切换。";
  });

  const activate = root.querySelector("[data-activate]");
  const markReviewed = root.querySelector("[data-mark-reviewed]");
  if (activate) {
    const acknowledgement = activate.querySelector("[data-ack-misses]");
    const submitButton = activate.querySelector('[data-activation-submit]');
    const syncSubmit = () => { submitButton.disabled = !acknowledgement.checked; };
    acknowledgement.addEventListener("change", syncSubmit);
    if (markReviewed) {
      markReviewed.addEventListener("click", () => {
        acknowledgement.checked = true;
        acknowledgement.focus();
        syncSubmit();
      });
    }
  }
  if (activate) {
    activate.addEventListener("submit", async event => {
      event.preventDefault();
      if (!activate.reportValidity()) return;
      const button = activate.querySelector('button[type="submit"]');
      const status = root.querySelector("[data-feedback]");
      button.disabled = true;
      status.textContent = "正在切换模型并给整卷待判样签补分…";
      status.dataset.tone = "pending";
      try {
        const expectedSignature = activate.dataset.expectedActive || null;
        const expectedVersion = Number(activate.dataset.expectedVersion || 0);
        await data.activateModel(roll.code, {
          signature: candidate.signature,
          candidate_signature: candidate.signature,
          expected_active_signature: expectedSignature,
          base_signature: expectedSignature,
          expected_version: expectedVersion,
          reviewed_false_negatives: true,
          acknowledged: true,
          confirmed: true,
        });
        await classifier(root);
        const next = root.querySelector("[data-feedback]");
        next.dataset.tone = "success";
        next.textContent = "候选版已启用；整卷待判样签和后续新到样签均按该次拟合出分。";
      } catch (error) {
        const message = error?.message || "启用失败，旧版和原有分数仍保留。";
        const currentSignature = error?.headers?.get?.("x-current-active-signature");
        const currentVersion = error?.headers?.get?.("x-current-active-version");
        const isVersionConflict = error?.headers?.get?.("x-model-conflict") === "active-version-changed";
        if (error?.status === 409 && isVersionConflict && activate.isConnected) {
          activate.dataset.expectedActive = currentSignature ?? "";
          if (currentVersion !== null && currentVersion !== undefined) {
            activate.dataset.expectedVersion = currentVersion;
          }
          const checkbox = activate.querySelector("[data-ack-misses]");
          if (checkbox) checkbox.checked = false;
          const baseCode = activate.querySelector("[data-review-base] code");
          if (baseCode) baseCode.textContent = currentSignature || "无（尚未启用）";
          const baseVersion = activate.querySelector("[data-review-version]");
          if (baseVersion && currentVersion !== null && currentVersion !== undefined) {
            baseVersion.textContent = currentVersion;
          }
          status.textContent = `${message} 已更新为最新在用版，请重新确认漏判后再次启用。`;
          status.dataset.tone = "error";
          button.disabled = true;
        } else if (error?.status === 409) {
          await classifier(root);
          const next = root.querySelector("[data-feedback]");
          if (next) {
            next.textContent = message;
            next.dataset.tone = "error";
          }
        } else {
          status.textContent = message;
          status.dataset.tone = "error";
          button.disabled = false;
        }
      }
    });
  }
  wireRoll(root, classifier);
}

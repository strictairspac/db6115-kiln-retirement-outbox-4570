import { api } from "../api/workbench.js";
import { errorText, field } from "../components/common/fields.js";
import { empty, pageHeading, section } from "../components/common/panel.js";
import { resultTable, table } from "../components/common/table.js";
import { submit } from "../hooks/submit.js";
import { States } from "../constants/states.js";
import { el } from "../utils/dom.js";
import { cell, download, time } from "../utils/format.js";

function reviewForm(id, saved) {
  const form = el("form", {id: "review-form"},
    field("复核意见", el("textarea", {name: "note", required: true, minlength: 3, maxlength: 500, rows: 3})),
    errorText(), el("button", {type: "submit"}, "签署复核"));
  submit(form, async values => saved(await api.submitReview(id, {note: values.get("note")})));
  return form;
}

function signature(review) {
  return el("div", {"data-testid": "reviewed", class: "signature"},
    el("strong", {}, `已签署 · ${review.actor}`), el("p", {}, review.note), el("time", {}, time(review.created_at)));
}

function receiptRows(receipts) {
  return table(["炉号", "退役证书", "批次", "资料", "交卷状态", "收据时间 s", "领取次数", "签署人", "签署时间"],
    receipts.map(receipt => [
      receipt.asset, receipt.certificate,
      el("a", {href: `#evidence/${receipt.run_id}`}, `#${receipt.run_id}`),
      receipt.case_title, receipt.handover_state ?? "—", cell(receipt.archived_at),
      cell(receipt.attempts), receipt.signed_by, time(receipt.signed_at),
    ]), "炉号历次回执");
}

function lookup() {
  const result = el("div", {"data-testid": "receipt-results"});
  const feedback = errorText();
  const input = el("input", {name: "asset", required: true, maxlength: 24, placeholder: "例如 OV-203",
    "aria-label": "炉号"});
  const form = el("form", {class: "receipt-lookup"},
    field("按炉号查询", input, "不区分批次，返回该炉号所有已签署的回执。"),
    feedback, el("button", {type: "submit"}, "查询"));
  submit(form, async values => {
    feedback.textContent = "";
    const found = await api.receipts(values.get("asset").trim().toUpperCase());
    result.replaceChildren(found.receipts.length ?
      receiptRows(found.receipts) :
      empty("该炉号还没有已签署的回执。"));
  });
  return el("div", {class: "receipt-lookup-panel"}, form, result);
}

function rebuildPanel(user, generations = []) {
  if (user.role !== "operator") return null;
  const status = el("div", {"data-testid": "rebuild-status"});
  const feedback = errorText();
  let task = generations.find(item => item.status === "building" || item.status === "ready") ||
    generations.find(item => item.status === "active") || null;
  let timer;

  function stop() {
    clearTimeout(timer);
  }

  function describe(state) {
    const progress = state.status === "active" ? "历史回执已全部补齐，查询使用这一代索引。"
      : `进度 ${state.cursor_run_id}/${state.target_run_id}，补齐期间查询仍使用上一代索引。`;
    return el("div", {class: "stack"},
      el("p", {}, `索引代次 #${state.generation} · ${States[state.status] || state.status}`),
      el("p", {}, `已补齐批次 ${state.indexed_runs} 个，收录回执 ${state.indexed_receipts} 张。${progress}`));
  }

  async function advance(generation) {
    try {
      task = await api.advanceRebuild(generation);
      status.replaceChildren(describe(task));
      if (task.status === "building") {
        timer = setTimeout(() => advance(generation), 800);
      } else if (task.status === "ready") {
        timer = setTimeout(() => activate(), 200);
      }
    } catch (error) {
      feedback.textContent = error.message;
    }
  }

  async function start() {
    stop();
    feedback.textContent = "";
    try {
      task = await api.startRebuild();
      status.replaceChildren(describe(task));
      if (task.status === "building") timer = setTimeout(() => advance(task.generation), 500);
      else if (task.status === "ready") timer = setTimeout(activate, 200);
    } catch (error) {
      feedback.textContent = error.message;
    }
  }

  async function activate() {
    if (!task) return;
    stop();
    feedback.textContent = "";
    try {
      task = await api.activateRebuild(task.generation);
      status.replaceChildren(describe(task));
    } catch (error) {
      feedback.textContent = error.message;
    }
  }

  const startButton = el("button", {type: "button", onclick: start},
    task?.status === "building" || task?.status === "ready" ? "继续补齐" : "重建回执索引");
  const activateButton = el("button", {type: "button", onclick: activate}, "切换到新索引");
  if (task) {
    status.replaceChildren(describe(task));
    if (task.status === "building") timer = setTimeout(() => advance(task.generation), 500);
  }
  return el("div", {}, el("div", {class: "button-row"}, startButton, activateButton), feedback, status);
}

export async function evidencePage(config, user, route) {
  const runs = (await api.runs()).filter(item => item.status === "done");
  const run = route.id ? await api.run(route.id) : runs[0];
  const search = section("炉号历次回执", lookup());
  const generations = user.role === "operator" ? await api.generations() : [];
  const rebuild = rebuildPanel(user, generations);
  const indexSection = rebuild ? section("回执索引维护", rebuild,
    el("p", {class: "empty"}, "重建在后台分批补齐历史回执，补齐后一次性切换；中断后再次点击可从已完成的进度继续。")) : null;

  if (!run?.result) {
    return el("div", {class: "page"},
      pageHeading(config.modules[3], null), search, indexSection,
      empty("成功执行一个批次后可以查看、签核和下载证据。"),
      el("a", {href: "#runs"}, config.modules[2]));
  }

  const review = await api.review(run.id);
  const issue = errorText();
  const button = el("button", {type: "button", onclick: async () => {
    button.disabled = true;
    issue.textContent = "";
    try {
      await download(await api.export(run.id), `evidence-${run.id}.json`);
    } catch (error) {
      issue.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }}, "导出证据");
  const signing = el("div", {});
  signing.append(review ? signature(review) : user.role === "reviewer" ?
    reviewForm(run.id, data => signing.replaceChildren(signature(data))) : empty("待复核员签署。"));
  const options = el("select", {"aria-label": "选择已完成的批次", onchange: event => {
    location.hash = `evidence/${event.target.value}`;
  }}, runs.map(item => el("option", {value: item.id, selected: item.id === run.id}, `#${item.id} ${item.case_title}`)));
  return el("div", {class: "page evidence"},
    pageHeading(config.modules[3], run.case_title, button),
    issue, options,
    search,
    el("section", {class: "feature evidence-summary"}, el("div", {}, el("h2", {}, "批次判定"), el("p", {}, run.result.summary)),
      el("details", {}, el("summary", {}, "证据摘要"), el("code", {}, run.digest))),
    el("dl", {class: "metrics"}, Object.entries(run.result.metrics).map(([label, value]) =>
      el("div", {}, el("dt", {}, label), el("dd", {}, cell(value))))),
    section("业务结果明细", run.result.rows.length ? resultTable(run.result.rows) : empty("此批次无明细。")),
    section("复核签署", signing),
    indexSection);
}

export const States = Object.freeze({
  queued: "等待执行", done: "已完成", failed: "执行失败",
  building: "补齐中", ready: "待切换", active: "生效中", retired: "已停用", cancelled: "已取消",
});

export const Actions = Object.freeze({
  create_case: "登记资料", enqueue: "提交执行", done: "执行完成", failed: "执行失败", review: "复核签署",
  index_rebuild_start: "重建索引", index_rebuild_activate: "切换索引", index_rebuild_cancel: "停用索引",
});

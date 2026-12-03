"use strict";
(() => {
  const $ = (id) => document.getElementById(id);
  const state = {
    sources: [],
    source: "",
    resource: "",
    page: 1,
    q: "",
    csrf: "",
    data: null,
    load: 0,
    draft: null,
    confirmed: false,
    busy: false,
  };
  const labels = {
    account_id: "账号 ID",
    upstream_email: "上游邮箱",
    tier: "档位",
    purpose: "用途",
    status: "状态",
    state: "状态",
    slot_id: "槽位",
    slot_state: "槽位状态",
    revision: "版本",
    updated_at: "更新时间",
    created_at: "创建时间",
    banned_at: "封禁时间",
    note: "备注",
    name: "名称",
    tiers: "允许档位",
    exclusive: "独占",
    error: "错误",
    egress_id: "代理 ID",
    label: "名称",
    exit_ip: "出口 IP",
    timezone: "时区",
    max_accounts: "账号上限",
    task_id: "任务 ID",
    lease_id: "席位",
    kind: "类型",
    started_at: "开始时间",
    finished_at: "结束时间",
    conversation_id: "对话 ID",
    id: "ID",
    expires_at: "到期时间",
    operation_id: "操作编号",
    actor: "管理员",
    resource: "资源",
    target: "对象",
    action: "操作",
    reason: "原因",
    description: "反馈内容",
    is_test: "测试反馈",
    resolved_at: "解决时间",
    email: "邮箱",
    is_admin: "管理员",
    verified_at: "邮箱验证时间",
    user_id: "用户 ID",
    product_id: "商品 ID",
    pool_policy: "共享方式",
    price_cents: "价格",
    paid_at: "付款时间",
    error_code: "错误分类",
    grant_id: "授权 ID",
    retain_until: "保留至",
    account_alias: "账号标识",
    enabled: "在售",
    duration_seconds: "时长",
    title: "名称",
    source_id: "来源 ID",
    user_ref: "原用户",
    order_ref: "原订单",
    account_ref: "原账号",
    promise: "原权益",
    source: "工作空间",
  };
  const states = {
    active: "正常",
    paused: "已暂停",
    off: "已停用",
    ready: "就绪",
    failed: "失败",
    running: "运行中",
    queued: "已排队",
    pending: "待处理",
    unknown: "结果待核实",
    applied: "已完成",
    new: "未处理",
    working: "处理中",
    resolved: "已解决",
    committed: "已导入",
    expired: "已过期",
    cancelled: "已取消",
    completed: "已完成",
    paid_pending: "已付款 · 待开通",
    refund_pending: "待退款处理",
    provisioning: "创建中",
    maintenance: "维护中",
    verified: "已核对",
    exception: "需处理",
    opening: "正在导入",
    unverified: "未验证",
  };
  const actionLabels = {
    state: "调整状态",
    note: "编辑备注",
    repair: "修复登录",
    detach: "移出槽位",
    move_slot: "迁移原账号到新槽",
    serving_site: "设置服役站",
    activate_serving_sites: "启用按服役站分配",
    archive: "归档",
    settings: "编辑配置",
    pause: "暂停槽位",
    resume: "恢复槽位",
    probe: "检查槽位",
    retry: "重试槽位操作",
    proxy: "更换代理",
    delete: "删除空槽位",
    abandon: "放弃失联任务跟踪",
    status: "处理反馈",
    kick: "退出所有设备",
    ban: "封禁用户并释放席位",
    reconcile: "重试权益开通",
    "refund-record": "记录已退金额",
    compensate: "补偿时长",
    toggle: "调整上下架",
    review: "更新核对状态",
    import: "导入账号",
    create: "新增",
  };
  const help = {
    repair:
      "在原槽位验证新 ST。验证成功后才替换原凭据；排队成功不代表账号已恢复。",
    import: "ST 将交给槽位验证身份后导入。请到「导入记录」查看最终结果。",
    detach:
      "移除已暂停账号与槽位的绑定，保留账号和审计记录；运行任务或导入未完成时会拒绝。",
    move_slot:
      "新槽验证通过才切换，不释放付费席位或改账号归属。请在导入记录确认结果。",
    delete: "仅删除已暂停且为空的槽位。已有账号、任务或导入时不能删除。",
    abandon:
      "只适用于上游状态未知的失联任务。放弃本地跟踪不代表上游生成已经停止。",
    "refund-record":
      "仅记录已经在支付渠道完成的退款，不发起打款，也不撤销用户权益。金额单位为分。",
    compensate:
      "补偿会同步镜像授权和本地权益。按秒输入，最多 30 天；网络超时请保留本次操作编号核查。",
    reconcile:
      "仅处理已验证付款、等待开通的订单。操作进入开通队列后，请刷新订单核实结果。",
    proxy: "代理变更会暂停槽位。请先确认没有运行中的任务。",
    kick: "使该用户现有登录会话失效，用户需要重新登录。",
    ban: "禁止该用户继续登录和使用公益站，释放商业及公益席位。保留订单与付款记录，不自动退款。",
  };
  const field = (key, label, type = "text", options = null) => ({
    key,
    label,
    type,
    options,
  });
  Object.assign(labels, {
    pool_policy: "共享方式",
    occupied: "占用席位",
    pending_tasks: "未结束任务",
    enrolled: "已纳入库存",
    page_status: "页面状态码",
    api_status: "API 状态码",
    signed_in: "页面登录态",
    checked_at: "检查时间",
    last_ok_at: "最后正常",
    activity_at: "最后活动",
    released_at: "释放时间",
    release_reason: "释放原因",
    mail_attempts: "邮件尝试数",
    mail_sent: "邮件发送时间",
  });
  Object.assign(actionLabels, { cancel: "取消候补", policy: "设置库存类型" });
  actionLabels.revoke = "撤销独立授权";
  Object.assign(labels, {
    provider_txn: "渠道流水号",
    order_id: "订单 ID",
    received_at: "接收时间",
    amount: "金额（分）",
    at: "记录时间",
    object_id: "对象 ID",
  });
  Object.assign(labels, { client_id: "授权来源", subject_ref: "使用者标识" });
  const forms = {
    policy: [
      field("pool_policy", "库存类型", "select", [
        "unassigned",
        "shared_3",
        "shared_5",
      ]),
    ],
    state: [field("state", "账号状态", "select", ["active", "paused", "off"])],
    serving_site: [field("site", "服役站（public 公益 / commercial 商业）", "select", ["public", "commercial"])],
    note: [field("note", "备注", "textarea")],
    repair: [field("session_token", "新 ST / 会话 JSON", "secret")],
    move_slot: [field("slot_id", "目标槽位 ID")],
    import: [
      field("slot_id", "目标槽位 ID"),
      field("tier", "档位", "select", ["plus", "pro", "free"]),
      field("session_token", "ST / 会话 JSON", "secret"),
    ],
    settings: [
      field("name", "槽位名称"),
      field("tiers", "允许档位（逗号分隔）"),
      field("exclusive", "独占槽位", "bool"),
    ],
    proxy: [field("proxy_url", "SOCKS5 代理链接", "password")],
    status: [
      field("status", "反馈状态", "select", ["new", "working", "resolved"]),
      field("is_test", "测试反馈", "bool"),
    ],
    "refund-record": [field("cents", "已退款金额（分）", "number")],
    compensate: [field("seconds", "补偿时长（秒）", "number")],
    toggle: [field("enabled", "商品在售", "bool")],
    review: [
      field("state", "核对状态", "select", [
        "pending",
        "verified",
        "exception",
      ]),
    ],
  };
  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text !== undefined) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }
  function button(text, fn, cls) {
    const e = el("button", text, cls);
    e.type = "button";
    e.addEventListener("click", fn);
    return e;
  }
  function message(id, text) {
    $(id).textContent = text;
    $(id).hidden = !text;
  }
  function source() {
    return state.sources.find((s) => s.id === state.source);
  }
  function pretty(key, value) {
    if (value === null || value === undefined || value === "") return "—";
    if (key === "price_cents") return "¥" + (value / 100).toFixed(2);
    if (
      key.endsWith("_at") ||
      ["expires_at", "retain_until", "reserved_until"].includes(key)
    ) {
      return value
        ? new Date(value * 1000).toLocaleString("zh-CN", { hour12: false })
        : "—";
    }
    if (["status", "state", "slot_state"].includes(key))
      return states[value] || value;
    if (["enabled", "is_admin", "is_test", "exclusive"].includes(key))
      return value ? "是" : "否";
    return typeof value === "object" ? JSON.stringify(value) : String(value);
  }
  function errText(error) {
    const names = {
      management_not_configured: "此工作空间尚未接通管理接口。",
      management_unavailable: "暂时无法读取目标服务，请稍后刷新。",
      management_result_unknown:
        "请求已发出，但尚未确认结果。请使用本次操作编号核实，勿另建重复操作。",
      record_changed: "记录已被更新。请关闭窗口并刷新后重新操作。",
      record_changed_or_rejected:
        "目标状态已变化，或不满足操作条件。请刷新并核对任务、槽位及账号状态。",
      connector_auth_failed: "管理连接器认证失败，需要核对服务配置。",
      operation_conflict: "操作编号已用于不同参数，请核查原操作。",
      not_pending: "订单不处于待开通状态。",
      refund_exceeds_payment: "累计退款金额不能超过已收金额。",
      cannot_kick_self: "不能在此退出当前管理员的全部设备。",
      cannot_ban_self: "不能封禁当前管理员。",
      ban_partial_retry_same_operation: "该用户的商业登录已禁用，但还有站点的封禁或释放未确认。请用同一操作编号核实并继续。",
      forbidden: "当前身份没有管理权限。",
      login_required: "登录已失效，请重新登录。",
    };
    return (
      (names[error.code] || error.message || "操作未完成。") +
      (error.ref ? " 诊断编号：" + error.ref : "")
    );
  }
  async function api(path, options = {}) {
    const response = await fetch("/api/manage/" + path, {
      credentials: "same-origin",
      ...options,
      headers: {
        "Content-Type": "application/json",
        ...(options.method ? { "x-csrf-token": state.csrf } : {}),
        ...options.headers,
      },
    });
    let data;
    try {
      data = await response.json();
    } catch {
      throw new Error("服务返回了无法识别的响应。");
    }
    if (!response.ok) {
      const error = new Error(data.message || "服务暂时不可用");
      error.code = data.error;
      error.ref = data.request_id;
      throw error;
    }
    return data;
  }
  function nav() {
    const n = $("sources");
    n.replaceChildren();
    state.sources.forEach((s) => {
      const b = button(
        s.label,
        () => select(s.id, s.resources[0].id),
        "source" + (s.id === state.source ? " active" : ""),
      );
      b.setAttribute("aria-current", s.id === state.source ? "page" : "false");
      n.append(b);
    });
    $("source-title").textContent = source().label;
    const tabs = $("resources");
    tabs.replaceChildren();
    source().resources.forEach((r) => {
      const b = button(
        r.label,
        () => select(state.source, r.id),
        "tab" + (r.id === state.resource ? " active" : ""),
      );
      b.setAttribute(
        "aria-current",
        r.id === state.resource ? "page" : "false",
      );
      tabs.append(b);
    });
  }
  function select(s, r, query = "") {
    state.source = s;
    state.resource = r;
    state.page = 1;
    state.q = query;
    $("query").value = query;
    state.data = null;
    message("notice", "");
    history.replaceState(null, "", "/manage" + (query ? "?q=" + encodeURIComponent(query) : "") + "#" + s + "/" + r);
    nav();
    load();
  }
  async function load() {
    const generation = ++state.load;
    state.data = null;
    $("table-region").setAttribute("aria-busy", "true");
    $("connection").textContent = "正在读取";
    $("table-head").replaceChildren();
    $("table-body").replaceChildren();
    $("empty").hidden = false;
    $("empty").textContent = "正在读取数据…";
    $("create-actions").replaceChildren();
    $("page-title").textContent =
      source().resources.find((r) => r.id === state.resource)?.label || "";
    $("description").textContent = source().label + " · 时间按本机时区显示";
    message("error", "");
    $("previous").disabled = true;
    $("next").disabled = true;
    try {
      const data = await api(
        state.source +
          "/data/" +
          state.resource +
          "?" +
          new URLSearchParams({ q: state.q, page: String(state.page) }),
      );
      if (generation !== state.load) return;
      state.data = data;
      render();
      $("connection").textContent = "数据已更新";
      $("updated").textContent =
        "更新于 " + new Date().toLocaleTimeString("zh-CN");
    } catch (e) {
      if (generation !== state.load) return;
      message("error", errText(e));
      $("connection").textContent = "读取失败";
      $("empty").textContent =
        "未能取得数据。请修复连接后刷新，当前未显示缓存结果。";
      $("total").textContent = "暂无结果";
    } finally {
      if (generation === state.load)
        $("table-region").setAttribute("aria-busy", "false");
    }
  }
  function render() {
    const data = state.data;
    const columns = data.columns.slice(0, 7);
    const head = el("tr");
    columns.forEach((c) => head.append(el("th", labels[c] || c)));
    head.append(el("th", "操作"));
    $("table-head").replaceChildren(head);
    $("caption").textContent = source().label + " · " + data.label;
    const body = $("table-body");
    body.replaceChildren();
    data.rows.forEach((row) => {
      const tr = el("tr");
      columns.forEach((c, i) => {
        const td = el("td");
        if (i === 0) {
          td.append(button(pretty(c, row[c]), () => detail(row), "row-link"));
        } else if (["state", "status", "slot_state"].includes(c)) {
          const v = row[c],
            tone = [
              "active",
              "ready",
              "applied",
              "committed",
              "resolved",
              "completed",
            ].includes(v)
              ? "good"
              : ["failed", "off", "expired"].includes(v)
                ? "bad"
                : "wait";
          td.append(el("span", pretty(c, v), "status " + tone));
        } else {
          td.textContent = pretty(c, row[c]);
          if (c.endsWith("_id")) td.className = "mono";
        }
        tr.append(td);
      });
      const controls = el("td");
      controls.append(button("查看", () => detail(row)));
      tr.append(controls);
      body.append(tr);
    });
    $("empty").hidden = !!data.rows.length;
    if (!data.rows.length) {
      $("empty").replaceChildren(
        el("strong", state.q ? "未找到匹配记录" : "暂时没有记录"),
        el(
          "span",
          state.q ? "可尝试邮箱、完整 ID 或状态。" : "当前来源尚无此类数据。",
        ),
      );
    }
    $("total").textContent =
      "共 " + data.total + " 条 · 每页 " + data.page_size + " 条";
    $("page-number").textContent =
      data.page + " / " + Math.max(1, Math.ceil(data.total / data.page_size));
    $("previous").disabled = state.page <= 1;
    $("next").disabled = state.page * data.page_size >= data.total;
    const creates = $("create-actions");
    creates.replaceChildren();
    if (data.create_actions?.includes("import"))
      creates.append(
        button("＋ 导入账号", () => openAction("import", null), "primary"),
      );
    if (data.create_actions?.includes("create"))
      creates.append(
        button(
          "＋ 新增" + data.label,
          () => openAction("create", null),
          "primary",
        ),
      );
    if (data.capability_note)
      $("description").textContent = source().label + " · " + data.capability_note;
  }
  function details(list, row) {
    list.replaceChildren();
    Object.entries(row)
      .filter(([k]) => !k.startsWith("_"))
      .forEach(([k, v]) => {
        list.append(el("dt", labels[k] || k), el("dd", pretty(k, v)));
      });
  }
  async function detail(row) {
    $("detail-title").textContent = state.data.label + "详情";
    details($("detail-data"), row);
    $("detail-actions").replaceChildren();
    $("detail-images").replaceChildren();
    $("detail").dataset.record = row._id;
    state.data.actions.forEach((a) =>
      $("detail-actions").append(
        button(actionLabels[a] || a, () => {
          $("detail").close();
          openAction(a, row);
        }),
      ),
    );
    if (state.resource === "access" && !row.released_at) {
      $("detail-actions").append(
        button("进入镜像", async () => {
          try {
            const result = await api(
              "commercial-pool/access/" +
                encodeURIComponent(row._id) +
                "/entry",
              { method: "POST", body: "{}" },
            );
            location.assign(result.entry_url);
          } catch (e) {
            $("detail-images").textContent = errText(e);
          }
        }),
      );
    }
    $("detail").showModal();
    if (state.resource === "feedback") {
      const s = state.source;
      try {
        const data = await api(s + "/feedback/" + encodeURIComponent(row._id));
        if (!$("detail").open || $("detail").dataset.record !== row._id) return;
        for (const id of data.images) {
          const img = el("img");
          img.src =
            "/api/manage/" + s + "/feedback-images/" + encodeURIComponent(id);
          img.alt = "用户提交的反馈截图";
          img.style.width = "100%";
          img.loading = "lazy";
          $("detail-images").append(img);
        }
      } catch (e) {
        $("detail-images").textContent = errText(e);
      }
    }
  }
  function fieldsFor(action) {
    if (action === "create" && state.resource === "access")
      return [
        field("subject_ref", "使用者标识"),
        field("tier", "档位", "select", ["plus", "pro", "free"]),
        field("minutes", "授权分钟数", "number"),
      ];
    if (action === "create" && state.resource === "slots")
      return [
        field("name", "槽位名称"),
        field("tiers", "允许档位（逗号分隔）"),
        field("exclusive", "独占槽位", "bool"),
        field("proxy_url", "SOCKS5 代理链接", "password"),
      ];
    if (action === "create" && state.resource === "proxies")
      return [
        field("label", "代理名称"),
        field("proxy_url", "SOCKS5 代理链接", "password"),
      ];
    return forms[action] || [];
  }
  function openAction(action, row) {
    state.draft = {
      action,
      row,
      fields: fieldsFor(action),
      source: state.source,
      resource: state.resource,
      operation_id: crypto.randomUUID().replaceAll("-", ""),
    };
    state.confirmed = false;
    state.busy = false;
    $("action-title").textContent = actionLabels[action] || action;
    $("action-target").textContent =
      source().label +
      " / " +
      state.data.label +
      " / " +
      (row ? row._id : "新增记录");
    $("action-help").textContent =
      help[action] || "提交前将检查当前状态；操作结果会记录在管理审计中。";
    $("reason").value = "";
    $("reason").disabled = false;
    message("action-error", "");
    $("confirmation").hidden = true;
    $("back-edit").hidden = true;
    $("submit-action").textContent = "检查变更";
    $("submit-action").disabled = false;
    $("operation-ref").textContent = "操作编号：" + state.draft.operation_id;
    const container = $("fields");
    container.replaceChildren();
    state.draft.fields.forEach((f) => {
      const label = el("label", f.label, "field");
      let input;
      if (f.type === "select" || f.type === "bool") {
        input = el("select");
        const options = f.type === "bool" ? ["false", "true"] : f.options;
        options.forEach((v) => {
          const opt = el(
            "option",
            f.type === "bool" ? (v === "true" ? "是" : "否") : states[v] || v,
          );
          opt.value = v;
          input.append(opt);
        });
      } else if (["textarea", "secret"].includes(f.type)) {
        input = el("textarea");
        input.rows = f.type === "secret" ? 4 : 2;
        input.spellcheck = false;
        input.maxLength = f.type === "secret" ? 60000 : 500;
      } else {
        input = el("input");
        input.type = f.type;
        input.maxLength = f.type === "password" ? 4096 : 200;
        if (f.type === "number") {
          input.min = "1";
          input.step = "1";
        }
      }
      input.name = f.key;
      input.setAttribute("aria-label", f.label);
      input.autocomplete = "off";
      input.required = f.key !== "note";
      let val = row?.[f.key];
      if (f.type === "bool") val = val ? "true" : "false";
      if (f.key === "tiers") {
        try {
          val = JSON.parse(val).join(",");
        } catch {
          val = "plus";
        }
      }
      if (val !== undefined && f.type !== "secret" && f.type !== "password")
        input.value = String(val);
      label.append(input);
      container.append(label);
    });
    $("action-dialog").showModal();
  }
  function resetDraft() {
    if (state.busy) return;
    state.draft = null;
    $("fields").replaceChildren();
    $("reason").value = "";
    $("confirmation-data").replaceChildren();
  }
  $("action-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    if (state.busy || !state.draft) return;
    message("action-error", "");
    const d = state.draft;
    if (!state.confirmed) {
      const values = {};
      for (const f of d.fields) {
        const input = $("action-form").elements.namedItem(f.key);
        let value = input.value;
        if (f.type === "number") value = Number(value);
        if (f.type === "bool") value = value === "true";
        if (f.key === "tiers")
          value = value
            .split(",")
            .map((s) => s.trim())
            .filter(Boolean);
        values[f.key] = value;
      }
      if (d.action === "compensate")
        values.expected_expires_at = d.row.expires_at;
      d.payload = {
        operation_id: d.operation_id,
        resource: d.resource,
        target: d.row ? d.row._id : "",
        action: d.action,
        reason: $("reason").value,
        version: d.row ? d.row._version : "",
        values,
      };
      details($("confirmation-data"), {
        source: source().label,
        target: d.payload.target || "新增记录",
        ...(d.action === "ban" ? { email: d.row.email } : {}),
        action: actionLabels[d.action],
        ...Object.fromEntries(
          d.fields.map((f) => [
            f.key,
            ["secret", "password"].includes(f.type)
              ? "已填写（不展示）"
              : values[f.key],
          ]),
        ),
        reason: d.payload.reason,
      });
      $("confirmation").hidden = false;
      $("back-edit").hidden = false;
      $("submit-action").textContent = "确认执行";
      [
        ...$("fields").querySelectorAll("input,select,textarea"),
        $("reason"),
      ].forEach((e) => (e.disabled = true));
      state.confirmed = true;
      return;
    }
    state.busy = true;
    $("submit-action").disabled = true;
    $("back-edit").disabled = true;
    try {
      const result = await api(d.source + "/operations", {
        method: "POST",
        body: JSON.stringify(d.payload),
      });
      state.busy = false;
      $("action-dialog").close();
      resetDraft();
      message(
        "notice",
        (result.state === "queued"
          ? "已提交到处理队列，请在对应记录中查看最终结果。"
          : "变更已完成。") +
          " 操作编号：" +
          result.operation_id,
      );
      await load();
    } catch (e) {
      message("action-error", errText(e));
      state.busy = false;
      $("submit-action").textContent = "用同一编号再次核实并执行";
      $("submit-action").disabled = false;
      $("back-edit").hidden = true;
      message(
        "operation-ref",
        "操作编号：" +
          d.operation_id +
          "。保留此窗口可用相同编号重试，系统不会重复执行同一变更。",
      );
    } finally {
      $("back-edit").disabled = false;
    }
  });
  $("back-edit").addEventListener("click", () => {
    state.confirmed = false;
    $("confirmation").hidden = true;
    $("back-edit").hidden = true;
    $("submit-action").textContent = "检查变更";
    [
      ...$("fields").querySelectorAll("input,select,textarea"),
      $("reason"),
    ].forEach((e) => (e.disabled = false));
  });
  document.querySelectorAll("[data-close]").forEach((b) =>
    b.addEventListener("click", () => {
      if (b.dataset.close === "action-dialog" && state.busy) return;
      $(b.dataset.close).close();
    }),
  );
  $("action-dialog").addEventListener("cancel", (e) => {
    if (state.busy) e.preventDefault();
  });
  $("action-dialog").addEventListener("close", resetDraft);
  $("search-form").addEventListener("submit", (e) => {
    e.preventDefault();
    state.q = $("query").value.trim();
    state.page = 1;
    load();
  });
  $("refresh").addEventListener("click", load);
  $("previous").addEventListener("click", () => {
    state.page--;
    load();
  });
  $("next").addEventListener("click", () => {
    state.page++;
    load();
  });
  $("logout").addEventListener("click", async () => {
    const r = await fetch("/api/auth/logout", {
      method: "POST",
      headers: { "x-csrf-token": state.csrf },
      credentials: "same-origin",
    });
    if (r.ok) location.href = "/login";
    else message("error", "退出失败，请刷新后重试。");
  });
  async function init() {
    try {
      const data = await api("catalog");
      state.sources = data.sources;
      state.csrf = data.csrf_token;
      $("operator").textContent = data.operator;
      const [s, r] = location.hash.slice(1).split("/");
      const found =
        state.sources.find((x) => x.id === s) ||
        state.sources.find((x) => x.id === "commercial-business");
      select(
        found.id,
        found.resources.some((x) => x.id === r) ? r : found.resources[0].id,
        new URLSearchParams(location.search).get("q") || "",
      );
    } catch (e) {
      message("error", errText(e));
      $("page-title").textContent = "无法打开管理工作台";
      $("connection").textContent = "验证失败";
      $("description").textContent = "请确认当前登录账号具有管理员权限。";
      $("table-region").setAttribute("aria-busy", "false");
    }
  }
  init();
})();

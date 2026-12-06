/* Deterministic design fixtures. Used only by the explicit prototype URL. */
(() => {
  "use strict";
  const definitions = [
    {strategy_id: "directional-target", version: "1.0.0", name: "BTC 目标仓位", execution_model: "target_position", run_mode: "one_shot", config_schema: {properties: {
      market: {type: "string", default: "BTC-PERP", title: "模拟市场"},
      account: {type: "string", default: "sim-directional", title: "模拟账户"},
      max_qty: {type: "number", default: "1.5", title: "最大目标数量"},
      stop_loss_bp: {type: "number", default: "100", title: "止损参考（BP）"}
    }}},
    {strategy_id: "two-leg-v1", version: "1.0.0", name: "双腿资金费配平", execution_model: "paired_legs", run_mode: "one_shot", config_schema: {properties: {
      target_usdt: {type: "number", default: "50", title: "单边目标（USDT）"},
      tranche_usdt: {type: "number", default: "200", title: "单组上限（USDT）"},
      edge_bp: {type: "number", default: "100", title: "开仓门槛 E（BP）"},
      floor_bp: {type: "number", default: "50", title: "最低配平线 F（BP）"}
    }}},
    {strategy_id: "openai-inventory", version: "1.0.0", name: "OpenAI 盘前库存价差", execution_model: "paired_legs", run_mode: "continuous", config_schema: {properties: {
      max_qty: {type: "number", default: "0.5", title: "每轮最大库存数量"},
      min_net_bp: {type: "number", default: "80", title: "扣费后最小价差（BP）"}
    }}}
  ];
  const fixtures = [
    {id: "prototype-directional", strategy_id: "directional-target", version: "1.0.0", name: "BTC 动量目标仓位", budget_usdt: "120", status: "DISABLED", params: {market: "BTC-PERP", account: "sim-directional"}, metrics: {target_qty: "0", actual_qty: "0", signal: "等待模拟信号"}},
    {id: "prototype-paired", strategy_id: "two-leg-v1", version: "1.0.0", name: "BTC 现货 / 永续配平", budget_usdt: "120", status: "PAUSED", params: {edge_bp: "100", floor_bp: "50"}, metrics: {phase: "OPEN", plan_status: "WAIT_HEDGE", target_usdt: "50", matched_open_usdt: "31.78", matched_close_usdt: "0", position_base: {A: "0.00082", B: "-0.00058"}, unpaired_qty: "0.00024", funding_actual: null, funding_predicted: "0.08", budgets: {OPEN: {cap:"0", used:"0", reserved:"0"}, CLOSE: {cap:"0", used:"0", reserved:"0"}}}},
    {id: "prototype-inventory", strategy_id: "openai-inventory", version: "1.0.0", name: "OpenAI 盘前库存价差", budget_usdt: "160", status: "STOPPED", params: {max_qty: "0.5", min_net_bp: "80"}, metrics: {rounds: 2, spread_bp: "112.8", realized_pnl: "1.42", fees: "0.48", inventory: [{venue: "Bitget", account: "sim-bg", instrument: "OPENAI-BG", available_base: "1.0", available_quote: "122.10"}, {venue: "Gate", account: "sim-gate", instrument: "OPENAI-GT", available_base: "0.5", available_quote: "171.68"}]}}
  ];
  const groups = [{id: "prototype-group", instance_id: "prototype-paired", status: "PARTIAL", phase: "OPEN", signal_id: "prototype-signal", intent_id: "prototype-intent", detail: "模拟首腿部分成交，等待第二腿配平", orders: ["prototype-order"]}];
  const orders = [{id: "prototype-order", group_id: "prototype-group", instance_id: "prototype-paired", side: "BUY", instrument: "BTC/USDT", status: "PARTIAL", quantity: "0.001", filled_qty: "0.00082", limit_price: "49880", venue_order_id: "SIM-0001"}];
  const fills = [{id: "prototype-fill", order_id: "prototype-order", trade_id: "SIM-TRADE-001", qty: "0.00082", price: "49880", fee: "0.04", fee_currency: "USDT", liquidity: "MAKER", time: "2026-11-08T05:42:10+08:00"}];
  const events = [{id: "prototype-event", instance_id: "prototype-paired", group_id: "prototype-group", type: "PARTIAL_FILL", message: "首腿成交已记账，暂停新风险并等待配平。", time: "2026-11-08T05:42:10+08:00"}];
  const alerts = [{id: "prototype-alert", instance_id: "prototype-paired", severity: "warning", title: "双腿尚未配平", message: "BTC 两腿相差 0.00024 BTC。等待对账和受限配平。"}];

  function state(empty = false) {
    return {
      mode: "OFFLINE_REPLAY", prototype: true, live_enabled: false, as_of: "2026-11-08T05:42:10+08:00",
      definitions: structuredClone(definitions), instances: empty ? [] : structuredClone(fixtures),
      groups: empty ? [] : structuredClone(groups), orders: empty ? [] : structuredClone(orders),
      fills: empty ? [] : structuredClone(fills), events: empty ? [] : structuredClone(events),
      alerts: empty ? [] : structuredClone(alerts), active_instance: empty ? null : "prototype-paired",
      recovery_required: false, market_scenario: "normal",
      policy: {live_enabled: false, active_limit: 1, leverage_max: 1, order_limit_usdt: "200"},
      accounts: empty ? [] : structuredClone(fixtures[2].metrics.inventory),
      summary: empty ? {} : {reserved_usdt: "120", realized_pnl: "1.42"}
    };
  }

  function apply(value, request) {
    const instance = value.instances.find(row => row.id === request.instance_id);
    const definition = value.definitions.find(row => row.strategy_id === request.strategy_id && row.version === request.version);
    if (request.action === "CREATE") {
      if (!definition) throw new Error("未找到原型策略版本。");
      const id = "prototype-" + (value.instances.length + 1);
      value.instances.push({...request, id, status: "DISABLED", metrics: {}, execution_model: definition.execution_model, run_mode: definition.run_mode});
      return id;
    }
    if (request.action === "IMPORT_TEXT") throw new Error("原型只预览策略包入口。校验使用本机模拟工作区。");
    if (request.action === "SCENARIO") {
      value.market_scenario = request.scenario;
      value.recovery_required = ["disconnect", "mismatch", "unknown"].includes(request.scenario);
      return;
    }
    if (!instance) throw new Error("未找到原型策略实例。");
    if (request.action === "START") {
      if (value.active_instance && value.active_instance !== instance.id) throw new Error("已有一个未结束实例。");
      instance.status = "RUNNING";
      value.active_instance = instance.id;
    } else if (request.action === "PAUSE") {
      instance.status = "PAUSED";
    } else if (request.action === "STOP") {
      instance.status = "STOPPED";
      if (value.active_instance === instance.id && Number(instance.metrics.unpaired_qty ?? 0) === 0 &&
          Number(instance.metrics.actual_qty ?? 0) === 0) value.active_instance = null;
    } else if (request.action === "RECONCILE") {
      value.recovery_required = false;
    } else if (request.action === "SIGNAL") {
      instance.metrics.target_qty = request.qty;
      instance.metrics.signal = "原型信号已记录";
    } else if (request.action === "STEP") {
      if (value.recovery_required) throw new Error("先完成对账。");
      if (instance.metrics.target_qty !== undefined) instance.metrics.actual_qty = instance.metrics.target_qty;
      if (instance.strategy_id === "openai-inventory") instance.metrics.rounds = (instance.metrics.rounds ?? 0) + 1;
    } else if (request.action === "CLOSE") {
      instance.status = "COMPLETED";
      instance.metrics.actual_qty = "0";
      instance.metrics.position_base = {A: "0", B: "0"};
      instance.metrics.unpaired_qty = "0";
      instance.metrics.matched_close_usdt = instance.metrics.matched_open_usdt;
      value.alerts = value.alerts.filter(row => row.instance_id !== instance.id);
      if (value.active_instance === instance.id) value.active_instance = null;
    }
  }

  window.strategyPlatformPrototype = {state, apply};
})();

import {watchCall} from "./investor.mjs";

const channel = "openclaw-weixin";
const labels = {"quote.price":"报价","quote.change_pct":"涨跌幅","minute.vwap":"分时均价",
  "minute.volume_5m_vs_prior":"五分钟量比",consecutive_1m:"连续分钟数"};

function notification(event) {
  const reason = event.reason === "risk" ? "风险提醒" : "机会提醒";
  const facts = event.evidence.map(fact =>
    (labels[fact.field] ?? fact.field)+" "+fact.value+"（条件值 "+fact.required+"，行情 "+fact.as_of+"）");
  return [event.symbol+" · "+reason, "触发时间 "+event.occurred_at,
    ...(facts.length ? facts : ["复核通过，事件未附行情时间，请先核对最新行情。"])].join("\n");
}

export async function pollWatch(api,job,route,current,failed) {
  let adapter;
  try { adapter = await api.runtime.channel.outbound.loadAdapter(channel); } catch { /* Report unavailable. */ }
  const notifications = typeof adapter?.sendText === "function";
  const {pin,cfg} = await route();
  const {jobs} = await watchCall(job,pin,cfg,"poll",{notifications});

  async function deliver(event_id) {
    const {pin,cfg} = await route();
    const {attempt} = await watchCall(job,pin,cfg,"claim",{event_id});
    if (!attempt) return;
    const target = await route();
    const {event} = await watchCall(job,target.pin,target.cfg,"dispatch",{event_id,attempt});
    const latest = await route();
    if (!current() || !event || event.type !== "notify.requested" || !event.active ||
        event.event_id !== event_id || !(Date.parse(event.expires_at) > Date.now())) return;
    let outcome = "unknown";
    try {
      const sent = await adapter.sendText({cfg:latest.cfg,accountId:job.account,to:job.sender,text:notification(event)});
      if (sent?.channel === channel) {
        if (sent.outcome === "not_sent") outcome = "not_sent";
        else if (sent.messageId) outcome = "accepted";
      }
    } catch { /* The adapter might already have submitted this message. */ }
    await watchCall(job,latest.pin,latest.cfg,"receipt",{event_id,attempt,outcome});
  }

  for (const item of jobs) {
    if (notifications && item.kind === "notify.requested") void deliver(item.event_id).catch(failed);
  }
}

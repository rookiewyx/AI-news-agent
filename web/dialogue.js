async function readAnswer(response, onEvent) {
  if (!response.headers.get("content-type")?.includes("text/event-stream")) return response.json();
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "", answer;
  try {
    while (true) {
      const {value, done} = await reader.read();
      if (done) break;
      buffer += value;
      let boundary;
      while ((boundary = buffer.indexOf("\n\n")) !== -1) {
        const frame = buffer.slice(0, boundary);
        buffer = buffer.slice(boundary + 2);
        const data = frame.split("\n").find((line) => line.startsWith("data: "));
        if (!data) continue;
        const event = JSON.parse(data.slice(6));
        if (event.event === "done") answer = event.result;
        else onEvent(event);
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
  if (!answer) throw new Error("问答连接中断，请稍后重试");
  return answer;
}

function isSavedChallenge(detail) {
  return detail?.code === "saved_approval_required" &&
    Number.isInteger(detail.expires_in) && detail.expires_in > 0 && detail.expires_in <= 120 &&
    typeof detail.token === "string" && /^[!-~]{1,1024}$/.test(detail.token);
}

// The prompt history lives only in this page. Visible messages are never used to refill it.
export function createDialogue(initialLimit = 6, {request = fetch, confirm = text => window.confirm(text)} = {}) {
  const histories = new Map([["research", []], ["general", []]]);
  let limit, rolling = false;
  const summaries = new Map();
  function setRolling(value) {
    rolling = value === true;
    summaries.clear();
  }

  function trim(messages) {
    if (messages.length > limit) messages.splice(0, messages.length - limit);
  }

  function setLimit(value) {
    if (![0, 6, 24].includes(value)) throw new RangeError("无效的历史消息数量");
    if (value < limit) summaries.clear();
    limit = value;
    for (const messages of histories.values()) trim(messages);
  }

  function payload(mode, question) {
    if (!limit) return {mode, question};
    if (/换个话题|另一个话题|新话题|不再讨论|忽略之前|new topic|switch topics|forget the previous/i.test(question)) {
      summaries.delete(mode);
      if (rolling) histories.get(mode).length = 0;
    }
    const summary = summaries.get(mode);
    return {mode, question, ...(summary ? {summary} : {}), history: histories.get(mode).map(item => ({...item}))};
  }

  function remember(mode, question, answer) {
    if (!limit) return;
    const messages = histories.get(mode);
    messages.push({role: "user", content: question},
      {role: "assistant", content: Array.from(answer).slice(0, 3000).join("")});
    if (rolling && messages.length > limit) {
      const previous = (summaries.get(mode) || "").split("\n").filter(Boolean);
      for (const item of messages.slice(0, messages.length - limit)) {
        if (item.role !== "user" || /收藏|书签|bookmark|saved/i.test(item.content)) continue;
        const parts = item.content.split(/[。！？\n]/).filter(text =>
          /以后|后续|偏好|关注|主要使用|每次|一直|默认|请记住/.test(text) && text.length <= 140);
        previous.push(...parts);
      }
      summaries.set(mode, [...new Set(previous)].slice(-4).join("\n"));
    }
    trim(messages);
  }

  async function send(mode, question, onEvent = () => {}) {
    // A confirmation authorizes only this exact request body, including its history.
    const body = JSON.stringify(payload(mode, question));
    const post = approval => request("/api/assistant", {
      method: "POST", mode: "same-origin", redirect: "error", cache: "no-store", body,
      headers: {"Accept": "text/event-stream", "Content-Type": "application/json",
        ...(approval ? {"X-Radar-Approval": approval} : {})}
    });
    let response = await post();
    let approved = false;
    if (!response.ok) {
      const detail = (await response.json().catch(() => null))?.detail;
      if (response.status !== 409 || mode !== "research" || !isSavedChallenge(detail)) {
        throw new Error(typeof detail === "string" ? detail : "请求失败，请稍后重试");
      }
      const expires = Date.now() + detail.expires_in * 1000;
      const accepted = confirm("允许将按本次问题筛选的收藏资料发送给配置的模型吗？\n" +
        "本轮最多开放只读收藏查询工具。授权仅可使用一次，" + detail.expires_in + " 秒内有效。" +
        "本轮问答不会自动带入后续对话。取消后不发送收藏资料。\n\n本次问题\n" + question);
      if (accepted !== true) throw new Error("本次未授权，未向模型发送收藏资料。");
      if (Date.now() >= expires) throw new Error("本次授权已过期，请重新提问。");
      // Never follow another challenge or display a server echo of the approval header.
      approved = true;
      response = await post(detail.token);
      if (!response.ok) throw new Error("本次授权已失效或请求未完成，请重新提问。");
    }
    const result = await readAnswer(response, onEvent);
    const security = result.execution?.security;
    if (!approved && !security?.saved_scope && !security?.saved_approved) {
      remember(mode, question, result.answer);
    }
    return result;
  }

  setLimit(initialLimit);
  return {setLimit, setRolling, payload, remember, send};
}

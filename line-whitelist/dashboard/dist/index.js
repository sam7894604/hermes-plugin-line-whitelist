/**
 * Hermes LINE Whitelist — Dashboard Plugin (LINE 授權主控台)
 *
 * The web console for LINE authorization. A side navigation splits the work into pages:
 *
 *   待處理          authorization changes waiting for confirmation (✅/❌, 24h countdown, before → after),
 *                   and new sources waiting for approval (approve / ignore, "authorized before" preview)
 *   群組與聊天室    one table of authorized groups/rooms; a row opens a drawer with mode, members, @ rule,
 *                   name and note; chats the bot was removed from sit below with "re-approve"
 *   私訊白名單      DM allowlist (add / remove)
 *   已忽略          ignored sources (undo)
 *   授權紀錄        every authorization change of the last 7 days, on every channel
 *   設定            which platforms may confirm, LINE admins, card admins, behaviour, env (read-only)
 *   對話紀錄        LINE communication records
 *
 * Reversible actions (ignore, remove a member, remove a DM user, un-ignore) apply at once and offer a
 * 5-second "復原", as does removing an admin; letting everyone DM the bot asks first; removing a chat's authorization (which clears its mode and member list) asks twice.
 *
 * A read that fails never looks like "nothing there": the last good data stays on screen with a retry, a
 * part that was never read says so, and the settings page is locked until its values are known.
 *
 * Calls the plugin's backend at /api/plugins/line-whitelist/. Plain IIFE, no build step. Uses
 * window.__HERMES_PLUGIN_SDK__ for React and SDK.fetchJSON for authenticated calls; registers via
 * window.__HERMES_PLUGINS__.register.
 */
(function () {
  "use strict";

  const SDK = window.__HERMES_PLUGIN_SDK__;
  if (!SDK) return;

  const { React } = SDK;
  const h = React.createElement;
  const { useState, useEffect, useCallback, useRef } = SDK.hooks;
  const API = "/api/plugins/line-whitelist";
  const HOUR = 3600;

  // ---------------------------------------------------------------------------
  // helpers
  // ---------------------------------------------------------------------------
  function cx() { return Array.prototype.filter.call(arguments, Boolean).join(" "); }

  function call(path, method, body) {
    const opts = { method: method || "GET" };
    if (body !== undefined) {
      opts.headers = { "Content-Type": "application/json" };
      opts.body = JSON.stringify(body);
    }
    return SDK.fetchJSON(API + path, opts);
  }

  // The backend's own ``detail``. fetchJSON's error carries it in ``body`` (text or parsed) on current Hermes, and
  // inside the message ("409: {\"detail\": …}") on older ones. "" when there is none.
  function detailOf(e) {
    const body = e && e.body;
    if (body && typeof body === "object") return typeof body.detail === "string" ? body.detail : "";
    const m = (String(body || "") + "\n" + String((e && e.message) || "")).match(/"detail"\s*:\s*("(?:[^"\\]|\\.)*")/);
    if (!m) return "";
    try { return JSON.parse(m[1]); } catch (err) { return m[1].slice(1, -1); }
  }

  function errText(e) { return detailOf(e) || String((e && e.message) || e || ""); }

  // Why a read failed, for people: the backend's own detail, else the HTTP status, else "no connection" when the
  // request itself failed, else whatever the error says (never a guess).
  function readErr(e) {
    if (e && e.friendly) return e.message;
    const detail = detailOf(e);
    if (detail) return detail;
    const msg = String((e && e.message) || e || "");
    const status = (e && Number(e.status)) || Number((msg.match(/^\s*(?:HTTP\s*)?([45]\d{2})\b/) || [])[1]);
    if (status) return "伺服器回應 " + status;
    if (!msg || (e && e.status === 0) || /failed to fetch|networkerror|load failed/i.test(msg)) return "連不上伺服器";
    return "伺服器回應異常：" + (msg.length > 80 ? msg.slice(0, 80) + "…" : msg);
  }

  function nowSec() { return Date.now() / 1000; }

  function leftText(expiresAt) {
    const s = Number(expiresAt || 0) - nowSec();
    if (s <= 0) return "已過期";
    const hrs = Math.floor(s / HOUR);
    const mins = Math.floor((s % HOUR) / 60);
    return (hrs ? hrs + " 小時 " : "") + mins + " 分後過期";
  }

  function ago(ts) {
    if (!ts) return "";
    const m = Math.round((nowSec() - Number(ts)) / 60);
    if (m < 1) return "剛剛";
    if (m < 60) return m + " 分鐘前";
    if (m < 60 * 24) return Math.round(m / 60) + " 小時前";
    return Math.round(m / 60 / 24) + " 天前";
  }

  function dayLabel(ts) {
    const d = new Date(Number(ts) * 1000);
    return (d.getMonth() + 1) + "/" + d.getDate();
  }

  function clock(ts) {
    const d = new Date(Number(ts) * 1000);
    return String(d.getHours()).padStart(2, "0") + ":" + String(d.getMinutes()).padStart(2, "0");
  }

  function dateText(ts) {
    if (!ts) return "";
    const d = new Date(Number(ts) * 1000);
    return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
  }

  function shortId(id) { id = String(id || ""); return id.length > 14 ? id.slice(0, 6) + "…" + id.slice(-4) : id; }

  const SCOPE_WORD = { dm: "私訊", user: "私訊", group: "群組", room: "聊天室" };
  const CHANNEL_WORD = { web: "Web console", line: "LINE 私訊", telegram: "Telegram", discord: "Discord" };
  const MENTION_WORD = { inherit: "跟隨全域設定", on: "需要 @", off: "不需 @" };
  function mentionKey(v) { return v === true ? "on" : (v === false ? "off" : "inherit"); }

  // Lazy LINE display-name lookup (backend caches too).
  const nameCache = {};
  function resolveName(type, id) {
    const key = type + ":" + id;
    if (!nameCache[key]) {
      nameCache[key] = call(`/resolve?type=${encodeURIComponent(type)}&id=${encodeURIComponent(id)}`)
        .then(function (d) { return d && d.resolved ? d.name : ""; })
        .catch(function () { return ""; });
    }
    return nameCache[key];
  }

  function useName(type, id, known) {
    const [name, setName] = useState(known || "");
    useEffect(function () {
      let alive = true;
      if (!known && type && id) {
        resolveName(type, id).then(function (n) { if (alive && n) setName(n); });
      } else {
        setName(known || "");
      }
      return function () { alive = false; };
    }, [type, id, known]);
    return name;
  }

  function Name(props) {
    const n = useName(props.type, props.id, props.name);
    return h("span", { className: "lw-nm" }, n || shortId(props.id));
  }

  function Tag(props) { return h("span", { className: cx("lw-tag", "lw-tag--" + (props.tone || "n")), title: props.title }, props.children); }

  function Btn(props) {
    return h("button", {
      type: props.submit ? "submit" : "button",
      className: cx("lw-btn", props.tone && "lw-btn--" + props.tone, props.small && "lw-btn--sm"), "aria-label": props.label,
      disabled: props.disabled, onClick: props.onClick, title: props.title,
    }, props.children);
  }

  // "✕" chip for one id. The button's label carries the person's name, resolved the same way as the chip text.
  function IdChip(props) {
    const known = useName(props.type, props.id, props.name);
    const n = known || shortId(props.id);
    return h("span", { className: "lw-chip", title: props.id },
      props.type ? h("span", { className: "lw-nm" }, n) : h("span", { className: "lw-id" }, props.id),
      h("button", { type: "button", "aria-label": "移除 " + (props.type ? n : props.id), title: props.why || "移除",
        disabled: props.disabled, onClick: function () { props.onRemove(props.type ? n : props.id); } }, "✕"));
  }

  function ReadFailed(props) {
    return h("div", { className: "lw-empty lw-empty--fail" },
      h("div", null, "讀取失敗，看不到" + props.what + "（" + props.why + "）。"),
      h(Btn, { small: true, onClick: props.onRetry }, "重試"));
  }

  // What to show instead of a part that has never been read: null once it has (stale data is still shown).
  function unread(d, key, what) {
    if (d.read[key]) return null;
    return d.failed[key] ? h(ReadFailed, { what: what, why: d.failed[key], onRetry: d.retry }) : h(Empty, null, "載入中…");
  }

  function Empty(props) { return h("div", { className: "lw-empty" }, props.children); }

  // ---------------------------------------------------------------------------
  // 待處理 — requests to confirm + new sources to approve
  // ---------------------------------------------------------------------------
  function ChannelPills(props) {
    const ch = props.channels || {};
    return h("div", { className: "lw-pills" },
      h("span", { className: "lw-pill lw-pill--on" }, "Web console"),
      ["line", "telegram", "discord"].map(function (k) {
        return h("span", { key: k, className: cx("lw-pill", ch[k] ? "lw-pill--on" : "lw-pill--off"),
          title: ch[k] ? "可以確認授權變更" : "未開放（設定裡可以開啟）" }, CHANNEL_WORD[k]);
      }));
  }

  function RequestCard(props) {
    const r = props.req;
    const agent = r.origin === "agent_tool";
    const where = (SCOPE_WORD[r.scope] || r.scope) + (r.chat_name ? "「" + r.chat_name + "」" : " " + shortId(r.chat_id));
    return h("div", { className: cx("lw-card", r.warning && "lw-card--warn") },
      h("div", { className: "lw-card-main" },
        h("div", { className: "lw-card-title" }, where),
        h("div", { className: "lw-card-sub" }, r.summary || ""),
        h("div", { className: "lw-meta" },
          h(Tag, { tone: agent ? "a" : "g" }, agent ? "助理工具" : "群內指令"),
          r.requested_by_name ? h("span", null, "提出者 " + r.requested_by_name) : null,
          h("span", null, "#" + r.id),
          h("span", null, ago(r.created_at)),
          (r.channels || []).length > 1
            ? h("span", null, "卡片也送到 " + r.channels.filter(function (c) { return c !== "web"; })
                .map(function (c) { return CHANNEL_WORD[c] || c; }).join("、"))
            : null)),
      h("div", { className: "lw-card-side" },
        h("div", { className: "lw-acts" },
          h(Btn, { tone: "no", disabled: props.busy, onClick: function () { props.onDecide(r, false); } }, "❌ 拒絕"),
          h(Btn, { tone: "ok", disabled: props.busy, onClick: function () { props.onDecide(r, true); } }, "✅ 確認")),
        h("div", { className: "lw-clock" }, leftText(r.expires_at))),
      r.before || r.after ? h("div", { className: "lw-diff" },
        h("div", null, h("em", null, "目前"), r.before || "—"),
        h("span", { "aria-hidden": true }, "→"),
        h("div", { className: "lw-diff-after" }, h("em", null, "確認後"), r.after || "—")) : null,
      r.warning ? h("div", { className: "lw-note" }, r.warning) : null);
  }

  function PendingCard(props) {
    const p = props.item;
    const scope = p.source_type || "";
    const isChat = scope === "group" || scope === "room";
    const prev = p.previous;
    let badge;
    if (isChat) {
      badge = prev ? h(Tag, { tone: "a" }, "先前授權過") : h(Tag, { tone: "n" }, "從未授權過的新" + (SCOPE_WORD[scope] || ""));
    } else {
      badge = h(Tag, { tone: "n" }, "私訊");
    }
    const restore = prev ? [
      prev.mode === "members" ? "只限指定成員 " + (prev.member_count || 0) + " 位" : "全員可對話",
      MENTION_WORD[mentionKey(prev.requires_mention)],
    ].join("・") : "";
    return h("div", { className: "lw-card" },
      h("div", { className: "lw-card-main" },
        h("div", { className: "lw-card-title" },
          h(Name, { type: scope === "dm" ? "user" : (scope === "group" ? "group" : null), id: p.id, name: p.name }), " ", badge),
        h("div", { className: "lw-meta" },
          h("span", null, ago(p.last_seen) + (isChat ? "有動靜" : "傳來訊息")),
          p.count ? h("span", null, "共 " + p.count + " 次") : null,
          h("span", { className: "lw-id" }, p.id))),
      h("div", { className: "lw-card-side" },
        h("div", { className: "lw-acts" },
          h(Btn, { disabled: props.busy, onClick: function () { props.onIgnore(p); } }, "忽略"),
          h(Btn, { tone: "ok", disabled: props.busy, onClick: function () { props.onApprove(p); } }, prev ? "核准並恢復" : "核准"))),
      prev ? h("div", { className: "lw-diff" },
        h("div", null, h("em", null, prev.left_at ? "機器人離開於" : "先前被取消授權"),
          prev.left_at ? dateText(prev.left_at) : "—"),
        h("span", { "aria-hidden": true }, "→"),
        h("div", { className: "lw-diff-after" }, h("em", null, "核准後恢復"), restore)) : null,
      (p.in_groups || []).length ? h("div", { className: "lw-note lw-note--info" },
        "已在授權群組：" + p.in_groups.map(function (g) { return g.name || shortId(g.id); }).join("、") +
        "。群組權限不會順帶開放私訊。") : null);
  }

  function InboxPage(props) {
    const d = props.data;
    return h("div", null,
      h("div", { className: "lw-hd" },
        h("div", null, h("h2", null, "待處理"),
          h("p", null, "第一個按下的管道算數，其他管道的卡片之後會顯示「已處理」。")),
        d.settings ? h(ChannelPills, { channels: d.settings.approval_channels }) : null),
      h("h3", null, "授權變更待確認 ", h("span", { className: "lw-n" }, d.read.requests ? d.requests.length : "")),
      unread(d, "requests", "等待確認的授權變更") || (d.requests.length
        ? d.requests.map(function (r) { return h(RequestCard, { key: r.id, req: r, busy: props.busy, onDecide: props.onDecide }); })
        : h(Empty, null, "沒有等待確認的授權變更。")),
      h("h3", null, "新來源待審 ", h("span", { className: "lw-n" }, d.read.pending ? d.pending.length : "")),
      unread(d, "pending", "新來源") || (d.pending.length
        ? d.pending.map(function (p) {
            return h(PendingCard, { key: p.id, item: p, busy: props.busy, onApprove: props.onApprove, onIgnore: props.onIgnore });
          })
        : h(Empty, null, "沒有新的來源在等待核准。")));
  }

  // ---------------------------------------------------------------------------
  // 群組與聊天室 — table + drawer
  // ---------------------------------------------------------------------------
  function ChatDrawer(props) {
    const row = props.row;
    const scope = row.scope;
    const [members, setMembers] = useState(null);
    const [membersErr, setMembersErr] = useState("");
    const box = useRef(null);
    const [name, setName] = useState(row.name || "");
    const [note, setNote] = useState(row.note || "");
    const [armed, setArmed] = useState(false);
    const [leaving, setLeaving] = useState(false);
    const current = useRef(row.id);
    current.current = row.id;
    const dirty = name !== (row.name || "") || note !== (row.note || "");

    const load = useCallback(function () {
      const id = row.id;
      call(`/members/${scope}/${encodeURIComponent(id)}`)
        .then(function (m) { if (current.current === id) { setMembers(m); setMembersErr(""); } })
        .catch(function (e) { if (current.current === id) setMembersErr(readErr(e)); });
    }, [scope, row.id]);
    useEffect(function () {
      setMembers(null); setMembersErr("");
      load(); setName(row.name || ""); setNote(row.note || ""); setArmed(false); setLeaving(false);
      if (box.current) box.current.focus();
    }, [row.id]);
    useEffect(function () { if (!dirty) setLeaving(false); }, [dirty]);

    // Esc closes; with unsaved text it asks for a second Esc instead of dropping it. Listens on the document
    // because focus falls back to the body when the focused button is disabled or removed.
    const onClose = useRef(null);
    onClose.current = props.onClose;
    useEffect(function () {
      function onKey(e) {
        if (e.key !== "Escape" || e.isComposing || e.defaultPrevented) return;
        if (dirty && !leaving) setLeaving(true); else onClose.current();
      }
      document.addEventListener("keydown", onKey);
      return function () { document.removeEventListener("keydown", onKey); };
    }, [dirty, leaving]);

    function run(p, toast, undo) {
      return props.act(p, toast, undo && function () { return undo().then(load); }).then(function (ok) { load(); return ok; });
    }
    const mode = members ? members.mode : row.mode;
    const list = members ? members.members : [];
    const known = members ? members.known.filter(function (k) { return !k.is_member; }) : [];
    const env = row.source === "env";

    return h("div", { className: "lw-drawer", ref: box, tabIndex: -1, role: "dialog", "aria-label": (row.name || row.id) + " 設定" },
      h("div", { className: "lw-drawer-hd" },
        h("div", null, h("h4", null, h(Name, { type: scope === "group" ? "group" : null, id: row.id, name: row.name })),
          h("div", { className: "lw-id" }, (SCOPE_WORD[scope] || scope) + "・" + row.id)),
        h(Btn, { small: true, onClick: props.onClose }, "關閉")),
      env ? h("div", { className: "lw-note" }, "這個" + SCOPE_WORD[scope] + "由 .env 授權。可以設定成員與 @ 規則，但不能在這裡移除授權。") : null,

      leaving ? h("div", { className: "lw-note", role: "alert" }, "名稱或備註還沒儲存，再按一次 Esc 就會放棄。") : null,

      h("h3", null, "誰能對話"),
      h("div", { className: "lw-seg", role: "group" },
        h("button", { type: "button", "aria-pressed": mode === "all", disabled: props.busy,
          onClick: function () { if (mode !== "all") run(call(`/members/${scope}/${encodeURIComponent(row.id)}/mode`, "POST", { mode: "all" }), "已改為全員可對話"); } }, "群裡所有人"),
        h("button", { type: "button", "aria-pressed": mode === "members", disabled: props.busy,
          onClick: function () { if (mode !== "members") run(call(`/members/${scope}/${encodeURIComponent(row.id)}/mode`, "POST", { mode: "members" }), "已改為只限指定成員"); } }, "只有指定成員")),
      mode === "members" && !members
        ? (membersErr ? h(ReadFailed, { what: "成員名單", why: membersErr, onRetry: load }) : h("p", { className: "lw-muted" }, "載入中…"))
        : mode === "members"
        ? h("div", null,
            membersErr ? h("div", { className: "lw-warn-text", role: "alert" }, "名單更新失敗（" + membersErr + "），以下是先前的名單。") : null,
            h("h3", null, "指定成員 ", h("span", { className: "lw-n" }, list.length + "（另加管理員）")),
            list.length
              ? h("div", { className: "lw-chips" }, list.map(function (m) {
                  return h(IdChip, { key: m.id, type: "user", id: m.id, name: m.name, disabled: props.busy, onRemove: function (who) {
                    run(call(`/members/${scope}/${encodeURIComponent(row.id)}/${encodeURIComponent(m.id)}`, "DELETE"),
                      "已移除 " + who,
                      function () { return call(`/members/${scope}/${encodeURIComponent(row.id)}`, "POST", { user_ids: [m.id] }); });
                  } });
                }))
              : h("div", { className: "lw-warn-text" }, "名單是空的，只有管理員能叫得動助理。"),
            h("h3", null, "從看過的成員加入 ", h("span", { className: "lw-n" }, "加入或發言過的人")),
            known.length
              ? h("div", { className: "lw-chips" }, known.map(function (k) {
                  return h("button", { key: k.id, type: "button", className: "lw-chip lw-chip--add", disabled: props.busy, title: k.id,
                    onClick: function () { run(call(`/members/${scope}/${encodeURIComponent(row.id)}`, "POST", { user_ids: [k.id] }), "已加入 " + (k.name || shortId(k.id))); } },
                    "＋ ", k.name || shortId(k.id));
                }))
              : h("div", { className: "lw-muted" }, "沒有其他看過的成員。成員在群裡發言或加入後會出現在這裡。"))
        : h("p", { className: "lw-muted" }, "切到「只有指定成員」時，先前的名單會保留。"),

      h("h3", null, "@ 規則"),
      h("select", { className: "lw-input", value: mentionKey(row.requires_mention), disabled: props.busy,
        onChange: function (e) {
          const v = e.target.value;
          run(call(`/entry/${scope}/${encodeURIComponent(row.id)}`, "POST", { requires_mention: v === "inherit" ? "inherit" : v === "on" }), "已更新 @ 規則");
        } }, ["inherit", "on", "off"].map(function (k) { return h("option", { key: k, value: k }, MENTION_WORD[k]); })),

      h("h3", null, "名稱與備註"),
      h("label", { className: "lw-field" }, h("span", null, "顯示名稱"),
        h("input", { className: "lw-input", value: name, onChange: function (e) { setName(e.target.value); } })),
      h("label", { className: "lw-field" }, h("span", null, "備註"),
        h("textarea", { className: "lw-input", rows: 2, value: note, onChange: function (e) { setNote(e.target.value); } })),
      h("div", { className: "lw-drawer-ft" },
        h(Btn, { tone: "no", disabled: props.busy || env, onClick: function () {
          if (!armed) { setArmed(true); return; }
          props.act(call(`/whitelist/${scope}/${encodeURIComponent(row.id)}`, "DELETE"), "已取消授權").then(function (ok) { if (ok) props.onClose(); });
        } }, armed ? "再按一次確認（模式與名單會清除）" : "取消授權…"),
        h(Btn, { tone: "ok", disabled: props.busy || !dirty,
          onClick: function () { run(call(`/entry/${scope}/${encodeURIComponent(row.id)}`, "POST", { name: name, note: note }), "已儲存"); } }, "儲存")));
  }

  // Two-step remove: the first click arms it, a second click within 4 s removes. Losing the mode and
  // member list cannot be undone, so it does not get the 5-second undo toast.
  function RemoveBtn(props) {
    const [armed, setArmed] = useState(false);
    useEffect(function () {
      if (!armed) return undefined;
      const t = setTimeout(function () { setArmed(false); }, 4000);
      return function () { clearTimeout(t); };
    }, [armed]);
    return h(Btn, { small: true, tone: "no", disabled: props.busy, label: (armed ? "確定移除 " : "移除 ") + props.who, onClick: function () {
      if (!armed) { setArmed(true); return; }
      setArmed(false);
      props.onConfirm();
    } }, armed ? "確定移除？" : "移除");
  }

  function AddForm(props) {
    const [id, setId] = useState("");
    const [note, setNote] = useState("");
    const scopes = props.scopes;
    const [scope, setScope] = useState(scopes[0][0]);
    function submit(e) {
      e.preventDefault();
      const v = id.trim();
      if (!v) return;
      props.act(call("/whitelist", "POST", { scope: scope, id: v, note: note.trim() || undefined }), "已加入 " + shortId(v))
        .then(function (ok) { if (ok) { setId(""); setNote(""); props.onDone(); } });
    }
    return h("form", { className: "lw-addform", onSubmit: submit },
      scopes.length > 1 ? h("select", { className: "lw-input", value: scope, onChange: function (e) { setScope(e.target.value); } },
        scopes.map(function (s) { return h("option", { key: s[0], value: s[0] }, s[1]); })) : null,
      h("input", { className: "lw-input lw-grow", placeholder: props.placeholder, value: id, onChange: function (e) { setId(e.target.value); } }),
      h("input", { className: "lw-input", placeholder: "備註（選填）", value: note, onChange: function (e) { setNote(e.target.value); } }),
      h(Btn, { tone: "ok", submit: true, disabled: props.busy || !id.trim() }, "加入"),
      h(Btn, { onClick: props.onDone }, "取消"));
  }

  function ChatsPage(props) {
    const d = props.data;
    const [q, setQ] = useState("");
    const [openId, setOpenId] = useState(null);
    const [adding, setAdding] = useState(false);
    const rows = [].concat(
      (d.authorized.groups || []).map(function (r) { return Object.assign({ scope: "group" }, r); }),
      (d.authorized.rooms || []).map(function (r) { return Object.assign({ scope: "room" }, r); }));
    const ql = q.trim().toLowerCase();
    const shown = rows.filter(function (r) { return !ql || [r.name, r.id, r.note].join(" ").toLowerCase().indexOf(ql) >= 0; });
    const table = useRef(null);
    function closeDrawer() {  // back to the row it was opened from
      const tr = table.current && Array.prototype.find.call(table.current.querySelectorAll("tr[data-key]"),
        function (el) { return el.getAttribute("data-key") === openId; });
      setOpenId(null);
      if (tr) tr.focus();
    }
    const open = rows.find(function (r) { return r.scope + ":" + r.id === openId; });
    return h("div", { className: "lw-rel" },
      h("div", { className: "lw-hd" },
        h("div", null, h("h2", null, "群組與聊天室"), h("p", null, "點一列打開設定：誰能對話、成員、@ 規則、名稱與備註。")),
        h(Btn, { tone: "ok", onClick: function () { setAdding(!adding); } }, "＋ 手動新增")),
      adding ? h(AddForm, { scopes: [["group", "群組（C…）"], ["room", "聊天室（R…）"]], placeholder: "群組或聊天室 ID",
        busy: props.busy, act: props.act, onDone: function () { setAdding(false); } }) : null,
      h("div", { className: "lw-tools" },
        h("input", { className: "lw-input lw-grow", placeholder: "搜尋名稱、ID 或備註", value: q, onChange: function (e) { setQ(e.target.value); } })),
      unread(d, "authorized", "已授權的群組") || h("div", { className: "lw-scroll", ref: table }, h("table", { className: "lw-tbl lw-stack" },
        h("thead", null, h("tr", null, ["名稱", "類型", "誰能對話", "@ 規則", "備註", ""].map(function (t, i) { return h("th", { key: i }, t); }))),
        h("tbody", null, shown.length ? shown.map(function (r) {
          const key = r.scope + ":" + r.id;
          return h("tr", { key: key, "data-key": key, className: cx("lw-click", openId === key && "lw-sel"), tabIndex: 0,
            onClick: function () { setOpenId(openId === key ? null : key); },
            onKeyDown: function (e) { if (e.key === "Enter") { e.preventDefault(); setOpenId(key); } } },
            h("td", { "data-l": "名稱" }, h(Name, { type: r.scope === "group" ? "group" : null, id: r.id, name: r.name }),
              r.source === "env" ? h(Tag, { tone: "n", title: "由 .env 授權" }, "🔒 env") : null,
              h("div", { className: "lw-id" }, r.id)),
            h("td", { "data-l": "類型" }, SCOPE_WORD[r.scope]),
            h("td", { "data-l": "誰能對話" }, r.mode === "members"
              ? h(Tag, { tone: "a" }, "指定成員 " + (r.member_count || 0)) : h(Tag, { tone: "g" }, "全員")),
            h("td", { "data-l": "@ 規則" }, MENTION_WORD[mentionKey(r.requires_mention)]),
            h("td", { "data-l": "備註" }, r.note || h("span", { className: "lw-muted" }, "—")),
            h("td", { "data-l": "", onClick: function (e) { e.stopPropagation(); }, onKeyDown: function (e) { e.stopPropagation(); } },
              r.source === "env" ? h("span", { className: "lw-muted", title: "要移除請從 .env 的 LINE_ALLOWED_GROUPS / LINE_ALLOWED_ROOMS 拿掉，存檔後按重新整理就生效" }, "在 .env 管理")
                : h(RemoveBtn, { busy: props.busy, who: r.name || shortId(r.id), onConfirm: function () {
                    return props.act(call(`/whitelist/${r.scope}/${encodeURIComponent(r.id)}`, "DELETE"), "已取消授權 " + (r.name || shortId(r.id)))
                      .then(function (ok) { if (ok && openId === key) setOpenId(null); return ok; });
                  } })));
        }) : h("tr", null, h("td", { colSpan: 6 }, h(Empty, null, rows.length ? "找不到符合的群組。" : "還沒有授權任何群組或聊天室。")))))),
      h("h3", null, "機器人已離開 ", h("span", { className: "lw-n" }, d.read.left ? d.left.length : "")),
      h("p", { className: "lw-muted" }, "機器人被移出時保留了模式與成員名單。重新核准會恢復原設定，機器人被邀回群裡後生效。"),
      unread(d, "left", "機器人已離開的群組") || (d.left.length ? h("div", { className: "lw-scroll" }, h("table", { className: "lw-tbl lw-stack" },
        h("thead", null, h("tr", null, ["名稱", "離開日", "保留的設定", ""].map(function (t, i) { return h("th", { key: i }, t); }))),
        h("tbody", null, d.left.map(function (c) {
          return h("tr", { key: c.scope + ":" + c.id },
            h("td", { "data-l": "名稱" }, h(Name, { type: c.scope === "group" ? "group" : null, id: c.id, name: c.name }), h("div", { className: "lw-id" }, c.id)),
            h("td", { "data-l": "離開日" }, dateText(c.left_at)),
            h("td", { "data-l": "保留的設定" }, c.mode === "members" ? "只限指定成員 " + (c.member_count || 0) + " 位" : "全員可對話"),
            h("td", { "data-l": "" }, h(Btn, { small: true, tone: "ok", disabled: props.busy, onClick: function () {
              props.act(call("/whitelist", "POST", { scope: c.scope, id: c.id }), "已重新核准 " + (c.name || shortId(c.id)));
            } }, "重新核准")));
        })))) : h(Empty, null, "沒有。")),
      open ? h(ChatDrawer, { row: open, busy: props.busy, act: props.act, onClose: closeDrawer }) : null);
  }

  // ---------------------------------------------------------------------------
  // 私訊白名單 / 已忽略
  // ---------------------------------------------------------------------------
  function DmPage(props) {
    const users = props.data.authorized.users || [];
    const [adding, setAdding] = useState(false);
    return h("div", null,
      h("div", { className: "lw-hd" },
        h("div", null, h("h2", null, "私訊白名單"), h("p", null, "名單上的人可以在 1:1 聊天室使用助理。群組權限不會順帶開放私訊。")),
        h(Btn, { tone: "ok", onClick: function () { setAdding(!adding); } }, "＋ 新增使用者")),
      adding ? h(AddForm, { scopes: [["user", "使用者"]], placeholder: "LINE userId（U…）", busy: props.busy, act: props.act,
        onDone: function () { setAdding(false); } }) : null,
      unread(props.data, "authorized", "私訊白名單") || (users.length ? h("div", { className: "lw-scroll" }, h("table", { className: "lw-tbl lw-stack" },
        h("thead", null, h("tr", null, ["名稱", "LINE userId", "備註", ""].map(function (t, i) { return h("th", { key: i }, t); }))),
        h("tbody", null, users.map(function (u) {
          return h("tr", { key: u.id },
            h("td", { "data-l": "名稱" }, h(Name, { type: "user", id: u.id, name: u.name }),
              u.admin ? h(Tag, { tone: "g" }, "管理員") : null,
              u.source === "env" ? h(Tag, { tone: "n" }, "🔒 env") : null),
            h("td", { "data-l": "userId" }, h("span", { className: "lw-id" }, u.id)),
            h("td", { "data-l": "備註" }, u.note || h("span", { className: "lw-muted" }, "—")),
            h("td", { "data-l": "" }, u.locked
              ? h("span", { className: "lw-muted" }, u.admin ? "受保護" : "在 .env 管理")
              : h(Btn, { small: true, tone: "no", disabled: props.busy, label: "移除 " + (u.name || shortId(u.id)), onClick: function () {
                  props.act(call(`/whitelist/user/${encodeURIComponent(u.id)}`, "DELETE"), "已移除 " + (u.name || shortId(u.id)),
                    function () { return call("/whitelist", "POST", { scope: "user", id: u.id, note: u.note || undefined }); });
                } }, "移除")));
        })))) : h(Empty, null, "私訊白名單是空的。")));
  }

  function IgnoredPage(props) {
    const rows = props.data.ignored;
    return h("div", null,
      h("div", { className: "lw-hd" }, h("div", null, h("h2", null, "已忽略"),
        h("p", null, "這些來源不會再通知你，機器人被踢出再邀請也一樣。取消忽略後，對方下一則訊息會重新進入待審。"))),
      unread(props.data, "ignored", "已忽略的來源") || (rows.length ? h("div", { className: "lw-scroll" }, h("table", { className: "lw-tbl lw-stack" },
        h("thead", null, h("tr", null, ["名稱", "類型", "忽略於", ""].map(function (t, i) { return h("th", { key: i }, t); }))),
        h("tbody", null, rows.map(function (x) {
          const scope = x.source_type || "";
          return h("tr", { key: x.id },
            h("td", { "data-l": "名稱" }, h(Name, { type: scope === "dm" ? "user" : (scope === "group" ? "group" : null), id: x.id, name: x.name }),
              h("div", { className: "lw-id" }, x.id)),
            h("td", { "data-l": "類型" }, SCOPE_WORD[scope] || "—"),
            h("td", { "data-l": "忽略於" }, dateText(x.ignored_at) || "—"),
            h("td", { "data-l": "" }, h(Btn, { small: true, disabled: props.busy, onClick: function () {
              props.act(call(`/ignored/${encodeURIComponent(x.id)}/restore`, "POST", { to_pending: true }),
                "已取消忽略，移回待審", function () { return call(`/pending/${encodeURIComponent(x.id)}/ignore`, "POST"); });
            } }, "取消忽略")));
        })))) : h(Empty, null, "沒有被忽略的來源。")));
  }

  // ---------------------------------------------------------------------------
  // 授權紀錄
  // ---------------------------------------------------------------------------
  const RESULT = {
    approved: ["已確認", "g"], rejected: ["已拒絕", "r"], expired: ["已過期", "n"], done: ["直接變更", "g"],
  };

  function AuditPage(props) {
    const [res, setRes] = useState("all");
    const [q, setQ] = useState("");
    const ql = q.trim().toLowerCase();
    const all = props.data.audit || [];
    const rows = all.filter(function (e) {
      const kind = e.kind === "event" ? "event" : e.result;
      return (res === "all" || kind === res) && (!ql || [e.text, e.origin_label, e.channel_label, e.actor].join(" ").toLowerCase().indexOf(ql) >= 0);
    });
    const segs = [["all", "全部"], ["approved", "已確認"], ["rejected", "已拒絕"], ["expired", "已過期"], ["done", "直接變更"], ["event", "LINE 事件"]];
    let day = "";
    const items = [];
    rows.forEach(function (e, i) {
      const dl = dayLabel(e.at);
      if (dl !== day) { day = dl; items.push(h("li", { key: "d" + i, className: "lw-day" }, dl)); }
      const r = e.kind === "event" ? ["LINE 事件", "n"] : (RESULT[e.result] || [e.result, "n"]);
      const how = e.kind === "request"
        ? (e.result === "expired" ? "24 小時內沒有人處理" : "在 " + (e.channel_label || "?") + (e.actor ? "（" + e.actor + "）" : "") + (e.result === "approved" ? "確認" : "拒絕"))
        : (e.kind === "event" ? "自動" : "在 " + e.channel_label + (e.actor && e.actor !== "dashboard" ? "（" + e.actor + "）" : "") + "直接修改");
      items.push(h("li", { key: i },
        h("time", null, clock(e.at)),
        h("div", null, h("b", null, e.text),
          h("div", { className: "lw-meta" },
            e.kind === "request" ? h("span", null, "來源 " + (e.origin_label || "—")) : null,
            h("span", null, how),
            e.request_id ? h("span", null, "#" + e.request_id) : null,
            e.outcome ? h("span", null, e.outcome) : null)),
        h(Tag, { tone: r[1] }, r[0])));
    });
    return h("div", null,
      h("div", { className: "lw-hd" }, h("div", null, h("h2", null, "授權紀錄"),
        h("p", null, "最近 7 天的所有授權變更，不論在哪個管道發生。更早的會自動清除。"))),
      h("div", { className: "lw-tools" },
        h("div", { className: "lw-seg", role: "group", "aria-label": "篩選" }, segs.map(function (s) {
          return h("button", { key: s[0], type: "button", "aria-pressed": res === s[0], onClick: function () { setRes(s[0]); } }, s[1]);
        })),
        h("input", { className: "lw-input lw-grow", placeholder: "搜尋群組、人名或管道", value: q, onChange: function (e) { setQ(e.target.value); } })),
      unread(props.data, "audit", "授權紀錄") ||
        (items.length ? h("ul", { className: "lw-log" }, items) : h(Empty, null, "這段期間沒有符合的紀錄。")));
  }

  // ---------------------------------------------------------------------------
  // 設定
  // ---------------------------------------------------------------------------
  function IdChips(props) {
    const [draft, setDraft] = useState("");
    const ids = props.ids || [];
    return h("div", null,
      h("div", { className: "lw-chips" },
        ids.length ? ids.map(function (id) {
          const last = props.min && ids.length <= props.min;
          return h(IdChip, { key: id, type: props.type, id: id, name: props.names && props.names[id], disabled: props.busy || last,
            why: last ? "至少要留 " + props.min + " 位" : "", onRemove: function (who) { props.onRemove(id, who); } });
        }) : h("span", { className: "lw-muted" }, props.emptyText || "尚未設定")),
      h("form", { className: "lw-addform lw-addform--tight", onSubmit: function (e) {
        e.preventDefault();
        const v = draft.trim();
        if (!v || ids.indexOf(v) >= 0) return;
        props.onAdd(v).then(function (ok) { if (ok) setDraft(""); });
      } },
        props.pick && props.pick.length ? h("select", { className: "lw-input", value: "", disabled: props.busy, onChange: function (e) {
          if (e.target.value) props.onAdd(e.target.value);
        } }, h("option", { value: "" }, "從私訊名單挑選…"), props.pick.filter(function (p) { return ids.indexOf(p.id) < 0; })
          .map(function (p) { return h("option", { key: p.id, value: p.id }, p.name || p.id); })) : null,
        h("input", { className: "lw-input lw-grow", placeholder: props.placeholder, value: draft, onChange: function (e) { setDraft(e.target.value); } }),
        h(Btn, { small: true, submit: true, disabled: props.busy || !draft.trim() }, "加入")),
      props.suggest && props.suggest.ids && props.suggest.ids.some(function (x) { return ids.indexOf(x) < 0; })
        ? h("div", { className: "lw-suggest" },
            h("span", { className: "lw-muted" }, "從 Hermes 的 " + props.suggest.source + " 加入："),
            props.suggest.ids.filter(function (x) { return ids.indexOf(x) < 0; }).map(function (x) {
              return h("button", { key: x, type: "button", className: "lw-chip lw-chip--add", disabled: props.busy,
                onClick: function () { props.onAdd(x); } }, "＋ ", h("span", { className: "lw-id" }, x));
            }))
        : null);
  }

  // Letting everyone DM the bot opens it to strangers, so turning it on asks first; turning it off does not.
  function AllowAllCheck(props) {
    const [asking, setAsking] = useState(false);
    return h("div", null,
      h("label", { className: "lw-chk" },
        h("input", { type: "checkbox", checked: props.checked, disabled: props.busy, onChange: function (e) {
          if (e.target.checked) setAsking(true); else { setAsking(false); props.onSet(false); }
        } }), "允許所有人私訊（不建議）"),
      asking && !props.checked ? h("div", { className: "lw-note", role: "alert" },
        h("div", null, "開放後，任何加了這個 LINE 帳號的人都能直接使用助理，不用經過核准。確定要開放嗎？"),
        h("div", { className: "lw-acts lw-acts--ask" },
          h(Btn, { small: true, onClick: function () { setAsking(false); } }, "取消"),
          h(Btn, { small: true, tone: "no", disabled: props.busy, onClick: function () { setAsking(false); props.onSet(true); } }, "確定開放所有人"))) : null);
  }

  function SettingsPage(props) {
    const d = props.data;
    const s = d.settings || {};
    const ch = s.approval_channels || {};
    const users = (d.authorized.users || []);
    const names = {};
    users.forEach(function (u) { names[u.id] = u.name; });
    const card = d.cardAdmins || {};
    function setSetting(key, value, toast) { return props.act(call(`/settings/${key}`, "POST", { value: value }), toast || "已儲存"); }
    const [notify, setNotify] = useState(s.unauthorized_notify || "");
    useEffect(function () { setNotify(s.unauthorized_notify || ""); }, [s.unauthorized_notify]);
    const env = d.env || {};
    // One id at a time in both directions, so 復原 is the opposite call.
    function idActions(path, what) {
      const url = function (id) { return path + "/" + encodeURIComponent(id); };
      return {
        onAdd: function (id) { return props.act(call(url(id), "POST"), "已新增" + what + " " + (names[id] || shortId(id))); },
        onRemove: function (id, who) {
          return props.act(call(url(id), "DELETE"), "已移除" + what + " " + who, function () { return call(url(id), "POST"); });
        },
      };
    }
    const blocked = unread(d, "settings", "設定");
    if (blocked) return h("div", null, h("div", { className: "lw-hd" }, h("h2", null, "設定")), blocked);
    return h("div", null,
      h("div", { className: "lw-hd" }, h("div", null, h("h2", null, "設定"), h("p", null, "改了立即生效，不用重啟 gateway。"))),
      d.failed.settings ? h("div", { className: "lw-note", role: "status" }, "讀不到最新的設定，以下是先前的內容，暫時不能修改。") : null,
      h("fieldset", { className: "lw-grid2", disabled: !!d.failed.settings },
        h("section", { className: "lw-panel" },
          h("h5", null, "哪些平台可以操作 LINE 授權"),
          h("p", null, "可以按確認／拒絕，也能用面板改名單。取消勾選後，那個平台的按鈕會回覆「目前沒有開放」。"),
          h("label", { className: "lw-chk" }, h("input", { type: "checkbox", checked: true, disabled: true }), "Web console ", h(Tag, { tone: "n" }, "一律開啟")),
          [["line", "LINE 私訊", "卡片推到管理員自己的 1:1 聊天室"], ["telegram", "Telegram", "核准卡片與 /line 面板"], ["discord", "Discord", "核准卡片"]].map(function (c) {
            return h("label", { key: c[0], className: "lw-chk" },
              h("input", { type: "checkbox", checked: !!ch[c[0]], disabled: props.busy, onChange: function (e) {
                const next = {};  // only the switch that changed; the backend keeps the others
                next[c[0]] = e.target.checked;
                setSetting("approval_channels", next, (e.target.checked ? "已開放 " : "已關閉 ") + c[1]);
              } }), c[1], " ", h("small", { className: "lw-muted" }, c[2]));
          })),
        h("section", { className: "lw-panel" },
          h("h5", null, "LINE 管理員"),
          h("p", null, "能下群內指令、在自己的 1:1 聊天室確認變更，永遠可以私訊。至少要留一位。"),
          h(IdChips, Object.assign({ ids: d.admins || [], type: "user", names: names, min: 1, busy: props.busy, placeholder: "LINE userId（U…）",
            pick: users.filter(function (u) { return u.source !== "env"; }) }, idActions("/admins", " LINE 管理員")))),
        h("section", { className: "lw-panel" },
          h("h5", null, "各平台卡片管理員"),
          h("p", null, "勾選的平台會把卡片私訊給這裡的人；沒有設定時改送未授權通知對象，再沒有就送到 Hermes 在該平台的 home channel。Hermes 自己的允許名單只列出來讓你一鍵加入，不會自動當成管理員。"),
          [["telegram", "Telegram user id"], ["discord", "Discord user id"], ["line", "LINE userId（除了管理員以外）"]].map(function (p) {
            return h("div", { key: p[0], className: "lw-field" }, h("span", null, p[1]),
              h(IdChips, Object.assign({ ids: card[p[0]] || [], type: p[0] === "line" ? "user" : null, names: names, busy: props.busy, placeholder: p[1],
                suggest: (d.suggestions || {})[p[0]] }, idActions("/card-admins/" + p[0], "卡片管理員"))));
          })),
        h("section", { className: "lw-panel" },
          h("h5", null, "對話行為"),
          h("p", null, "群組沒有個別設定時用這裡的值。"),
          [["requires_mention", "群組裡需要 @ 才回應"], ["observe_unmentioned", "旁聽未 @ 的訊息，當作上下文"]].map(function (b) {
            return h("label", { key: b[0], className: "lw-chk" },
              h("input", { type: "checkbox", checked: !!s[b[0]], disabled: props.busy, onChange: function (e) { setSetting(b[0], e.target.checked); } }), b[1]);
          }),
          h(AllowAllCheck, { checked: !!s.allow_all_users, busy: props.busy, onSet: function (v) { setSetting("allow_all_users", v); } }),
          h("div", { className: "lw-row2" },
            h(NumberField, { label: "媒體保留天數", value: s.retention_days, min: 1, busy: props.busy, onSave: function (v) { setSetting("retention_days", v); } }),
            h(NumberField, { label: "媒體回溯時間窗（分）", value: s.media_backfill_window_minutes, min: 0, busy: props.busy, onSave: function (v) { setSetting("media_backfill_window_minutes", v); } })),
          h("label", { className: "lw-field" }, h("span", null, "未授權通知對象（例如 telegram:123456）"),
            h("div", { className: "lw-addform lw-addform--tight" },
              h("input", { className: "lw-input lw-grow", value: notify, onChange: function (e) { setNotify(e.target.value); } }),
              h(Btn, { small: true, disabled: props.busy || notify === (s.unauthorized_notify || ""), onClick: function () { setSetting("unauthorized_notify", notify.trim() || null); } }, "儲存")))),
        h("section", { className: "lw-panel" },
          h("h5", null, "由 .env 管理（唯讀）"),
          h("p", null, "要改請編輯 .env；LINE_ALLOWED_* 存檔後按重新整理就生效，不用重啟。這裡只顯示數量，不顯示 ID 或 token。"),
          h("table", { className: "lw-tbl" }, h("tbody", null,
            [["LINE_ALLOWED_GROUPS", env.LINE_ALLOWED_GROUPS_count], ["LINE_ALLOWED_ROOMS", env.LINE_ALLOWED_ROOMS_count],
             ["LINE_ALLOWED_USERS", env.LINE_ALLOWED_USERS_count], ["LINE_ALLOW_ALL_USERS", env.LINE_ALLOW_ALL_USERS || "未設定"]].map(function (r) {
              return h("tr", { key: r[0] }, h("td", null, h("span", { className: "lw-id" }, r[0])),
                h("td", { className: "lw-num" }, typeof r[1] === "number" ? r[1] + " 個" : String(r[1] == null ? 0 : r[1])));
            }))))));
  }

  function NumberField(props) {
    const [v, setV] = useState(props.value == null ? "" : String(props.value));
    useEffect(function () { setV(props.value == null ? "" : String(props.value)); }, [props.value]);
    const changed = v !== (props.value == null ? "" : String(props.value));
    return h("label", { className: "lw-field" }, h("span", null, props.label),
      h("div", { className: "lw-addform lw-addform--tight" },
        h("input", { className: "lw-input lw-num-in", type: "number", min: props.min, value: v, onChange: function (e) { setV(e.target.value); } }),
        changed ? h(Btn, { small: true, disabled: props.busy || v === "", onClick: function () { props.onSave(Number(v)); } }, "儲存") : null));
  }

  // ---------------------------------------------------------------------------
  // 對話紀錄
  // ---------------------------------------------------------------------------
  function RecordsPage() {
    const [records, setRecords] = useState(null);
    const [sel, setSel] = useState(null);
    const [msgs, setMsgs] = useState(null);
    const [err, setErr] = useState("");
    const [msgErr, setMsgErr] = useState("");
    function load() {
      setErr("");
      call("/records?limit=50").then(function (d) { setRecords((d && d.records) || []); }).catch(function (e) { setErr(readErr(e)); });
    }
    useEffect(load, []);
    function loadMsgs(id) {
      setMsgs(null); setMsgErr("");
      call(`/records?session_id=${encodeURIComponent(id)}`).then(function (d) { setMsgs((d && d.messages) || []); })
        .catch(function (e) { setMsgErr(readErr(e)); });
    }
    function open(id) {
      if (sel === id) { setSel(null); setMsgs(null); return; }
      setSel(id); loadMsgs(id);
    }
    return h("div", null,
      h("div", { className: "lw-hd" }, h("div", null, h("h2", null, "對話紀錄"), h("p", null, "最近 50 個 LINE 對話。點一筆展開訊息。"))),
      err ? h(ReadFailed, { what: "對話紀錄", why: err, onRetry: load }) : records === null ? h(Empty, null, "載入中…") : (records.length ? h("div", { className: "lw-records" }, records.map(function (r) {
        return h("div", { key: r.session_id },
          h("button", { type: "button", className: cx("lw-record", sel === r.session_id && "lw-sel"), onClick: function () { open(r.session_id); } },
            h("span", { className: "lw-nm" }, r.title || r.session_key || r.session_id),
            h("span", { className: "lw-muted" }, (r.message_count == null ? "?" : r.message_count) + " 則・" + ago(r.last_active || r.started_at))),
          sel === r.session_id ? h("div", { className: "lw-msgs" }, msgErr
            ? h(ReadFailed, { what: "訊息", why: msgErr, onRetry: function () { loadMsgs(r.session_id); } }) : msgs === null ? h("div", { className: "lw-muted" }, "載入中…")
            : (msgs.length ? msgs.map(function (m, i) {
                return h("div", { key: i, className: cx("lw-msg", "lw-msg--" + (m.role || "user")) },
                  h("span", { className: "lw-msg-role" }, m.role || "user"),
                  h("span", null, typeof m.content === "string" ? m.content : JSON.stringify(m.content)));
              }) : h("div", { className: "lw-muted" }, "沒有訊息"))) : null);
      })) : h(Empty, null, "還沒有 LINE 對話。")));
  }

  // ---------------------------------------------------------------------------
  // page shell
  // ---------------------------------------------------------------------------
  const PAGES = [
    ["inbox", "待處理"], ["chats", "群組與聊天室"], ["dm", "私訊白名單"], ["ignored", "已忽略"],
    ["sep"], ["audit", "授權紀錄（7 天）"], ["settings", "設定"], ["records", "對話紀錄"],
  ];

  function remembered() {
    try { return window.sessionStorage.getItem("hermes-lw-page") || "inbox"; } catch (e) { return "inbox"; }
  }

  const PART_WORD = {
    requests: "授權變更", pending: "新來源", ignored: "已忽略", left: "已離開的群組", authorized: "授權名單",
    settings: "設定", audit: "授權紀錄",
  };

  // Shown when a refresh failed for something already on screen (a part never read shows its own message).
  function StaleBanner(props) {
    const d = props.data;
    const keys = Object.keys(PART_WORD).filter(function (k) { return d.failed[k] && d.read[k]; });
    if (!keys.length) return null;
    const oldest = Math.min.apply(null, keys.map(function (k) { return d.read[k]; }));
    return h("div", { className: "lw-err", role: "alert" },
      h("span", null, keys.map(function (k) { return PART_WORD[k]; }).join("、") + "更新失敗（" + d.failed[keys[0]] + "），畫面上是 " +
        clock(oldest) + " 的資料。"),
      h("button", { type: "button", className: "lw-err-retry", onClick: d.retry }, "重試"));
  }

  function LineWhitelistPage() {
    const [page, setPage] = useState(remembered);
    const [busy, setBusy] = useState(false);
    const [error, setError] = useState(null);
    const [toast, setToast] = useState(null);
    const [, setTick] = useState(0);
    const toastTimer = useRef(null);
    const [data, setData] = useState({
      requests: [], pending: [], ignored: [], left: [], authorized: { users: [], groups: [], rooms: [] },
      settings: null, admins: [], cardAdmins: {}, env: {}, audit: [], suggestions: {},
      read: {},    // part -> when it was last read (epoch seconds); absent = never
      failed: {},  // part -> why its latest read failed
    });

    const loadAll = useCallback(function () {
      // One part: its new fields, or why it could not be read. A failed part keeps what is on screen.
      function get(key, path, pick) {
        return call(path).then(function (d) { return { key: key, value: pick(d || {}) }; })
          .catch(function (e) { return { key: key, error: readErr(e) }; });
      }
      return Promise.all([
        get("requests", "/requests", function (d) { return { requests: d.requests || [] }; }),
        get("pending", "/pending", function (d) { return { pending: d.pending || [] }; }),
        get("ignored", "/ignored", function (d) { return { ignored: d.ignored || [] }; }),
        get("left", "/left", function (d) { return { left: d.left || [] }; }),
        get("authorized", "/authorized", function (d) { return { authorized: Object.assign({ users: [], groups: [], rooms: [] }, d) }; }),
        get("settings", "/settings", function (d) {
          if (!d.settings) throw Object.assign(new Error("設定內容不完整"), { friendly: true });
          return { settings: d.settings, admins: d.admins || [], cardAdmins: d.card_admins || {}, env: d.env || {}, suggestions: d.suggestions || {} };
        }),
        get("audit", "/audit", function (d) { return { audit: d.entries || [] }; }),
      ]).then(function (parts) {
        setData(function (prev) {
          const next = Object.assign({}, prev, { read: Object.assign({}, prev.read), failed: {} });
          parts.forEach(function (p) {
            if (p.error) { next.failed[p.key] = p.error; return; }
            Object.assign(next, p.value);
            next.read[p.key] = nowSec();
          });
          return next;
        });
      });
    }, []);

    useEffect(function () {
      loadAll();
      const poll = setInterval(function () { loadAll(); }, 30000);
      const tick = setInterval(function () { setTick(function (t) { return t + 1; }); }, 30000);
      return function () { clearInterval(poll); clearInterval(tick); };
    }, [loadAll]);

    function go(p) {
      setPage(p);
      try { window.sessionStorage.setItem("hermes-lw-page", p); } catch (e) { /* private mode */ }
    }

    function showToast(text, undo) {
      clearTimeout(toastTimer.current);
      setToast({ text: text, undo: undo || null });
      toastTimer.current = setTimeout(function () { setToast(null); }, 5000);
    }

    // Run one mutation, then reload everything. ``undo`` (a function returning a promise) adds a 復原 button.
    const act = useCallback(function (promise, okText, undo) {
      setBusy(true);
      return promise
        .then(function (res) { setError(null); if (okText) showToast(okText, undo); return res; })
        .catch(function (e) { setError(errText(e)); throw e; })
        .finally(function () { setBusy(false); loadAll(); });
    }, [loadAll]);

    function doUndo() {
      const t = toast;
      setToast(null);
      if (t && t.undo) act(Promise.resolve().then(t.undo), "已復原").catch(function () {});
    }

    const onDecide = function (r, approve) {
      act(call(`/requests/${encodeURIComponent(r.id)}/${approve ? "approve" : "reject"}`, "POST"),
        (approve ? "已確認 #" : "已拒絕 #") + r.id).catch(function () {});
    };
    const onApprove = function (p) {
      act(call(`/pending/${encodeURIComponent(p.id)}/approve`, "POST", {}), "已核准 " + (p.name || shortId(p.id))).catch(function () {});
    };
    const onIgnore = function (p) {
      act(call(`/pending/${encodeURIComponent(p.id)}/ignore`, "POST"), "已忽略 " + (p.name || shortId(p.id)),
        function () { return call(`/ignored/${encodeURIComponent(p.id)}/restore`, "POST", { to_pending: true }); }).catch(function () {});
    };

    const counts = {
      inbox: data.requests.length + data.pending.length,
      chats: (data.authorized.groups || []).length + (data.authorized.rooms || []).length,
      dm: (data.authorized.users || []).length,
      ignored: data.ignored.length,
    };
    // Pages get a promise of true/false (applied or not), never a rejection; the error banner shows why.
    const props = { data: Object.assign({ retry: loadAll }, data), busy: busy, act: function (p, t, u) {
      return act(p, t, u).then(function () { return true; }, function () { return false; });
    } };

    let body;
    if (page === "chats") body = h(ChatsPage, props);
    else if (page === "dm") body = h(DmPage, props);
    else if (page === "ignored") body = h(IgnoredPage, props);
    else if (page === "audit") body = h(AuditPage, props);
    else if (page === "settings") body = h(SettingsPage, props);
    else if (page === "records") body = h(RecordsPage, null);
    else body = h(InboxPage, Object.assign({}, props, { onDecide: onDecide, onApprove: onApprove, onIgnore: onIgnore }));

    return h("div", { className: "lw" },
      h("nav", { className: "lw-nav", "aria-label": "LINE 授權" },
        h("div", { className: "lw-brand" }, h("i", null, "L"), h("div", null, "LINE 授權", h("small", null, "Web console"))),
        PAGES.map(function (p, i) {
          if (p[0] === "sep") return h("div", { key: "sep" + i, className: "lw-sep" });
          const n = counts[p[0]];
          return h("button", { key: p[0], type: "button", className: "lw-nav-a", "aria-current": page === p[0] ? "page" : undefined,
            onClick: function () { go(p[0]); } },
            p[1], n ? h("b", { className: p[0] === "inbox" ? "lw-badge--amb" : undefined }, n) : null);
        }),
        h("button", { type: "button", className: "lw-nav-a lw-refresh", onClick: function () { loadAll(); } }, "↻ 重新整理")),
      h("main", { className: "lw-main" },
        page === "records" ? null : h(StaleBanner, { data: props.data }),
        error ? h("div", { className: "lw-err", role: "alert" }, error,
          h("button", { type: "button", onClick: function () { setError(null); } }, "✕")) : null,
        body),
      toast ? h("div", { className: "lw-toast", role: "status" }, h("span", null, toast.text),
        toast.undo ? h("button", { type: "button", onClick: doUndo }, "復原") : null) : null);
  }

  // ---------------------------------------------------------------------------
  // Register
  // ---------------------------------------------------------------------------
  if (window.__HERMES_PLUGINS__ && typeof window.__HERMES_PLUGINS__.register === "function") {
    window.__HERMES_PLUGINS__.register("line-whitelist", LineWhitelistPage);
  }
})();

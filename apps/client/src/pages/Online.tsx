import {
  CloudServerOutlined,
  CompassOutlined,
  DisconnectOutlined,
  PlayCircleOutlined,
  ReloadOutlined,
  StopOutlined,
  SyncOutlined,
} from "@ant-design/icons";
import {
  Alert, Button, Card, Descriptions, Empty, Form, Input, Space, Table, Tag, message,
} from "antd";
import { useCallback, useEffect, useState } from "react";
import { api } from "../api";
import {
  OnlineError, loadOnline, loginOnline, logoutOnline, onlineAbandonFlight,
  onlineBriefing, onlineCurrentRoster, onlineCursor, onlineDraw, onlineFlights,
  onlineHealth, onlineRequest, onlineStartFlight, onlineSync, onlineSyncBatch,
  saveOnline, setOnlineCursor,
  type DispatchBriefing, type OnlineFlight, type OnlineRoster, type OnlineState,
  type OutboxBatchItem,
} from "../online";
import { useI18n } from "../i18n";

interface SyncEvent {
  id: number;
  kind: string;
  entity: string | null;
  entity_id: string | null;
  created_at: string;
}

/** UI-13：联机页的状态/角色/事件枚举本地化（以前英文模式也是原文枚举）。 */
const ROLE_LABEL: Record<string, { zh: string; en: string }> = {
  ADMIN: { zh: "管理员", en: "Admin" },
  DISPATCHER: { zh: "签派", en: "Dispatcher" },
  PILOT: { zh: "飞行员", en: "Pilot" },
};

const ROSTER_LABEL: Record<string, { zh: string; en: string }> = {
  LOCKED: { zh: "待开始", en: "Locked" },
  IN_PROGRESS: { zh: "执行中", en: "In progress" },
  COMPLETED: { zh: "已完成", en: "Completed" },
  CANCELLED: { zh: "已取消", en: "Cancelled" },
  EXPIRED: { zh: "已过期", en: "Expired" },
};

const LEG_LABEL: Record<string, { zh: string; en: string }> = {
  PLANNED: { zh: "计划", en: "Planned" },
  HELD: { zh: "待开始", en: "Held" },
  IN_PROGRESS: { zh: "执行中", en: "In progress" },
  COMPLETED: { zh: "已完成", en: "Completed" },
  CANCELLED: { zh: "已取消", en: "Cancelled" },
};

const EVENT_LABEL: Record<string, { zh: string; en: string }> = {
  CREATE: { zh: "创建", en: "Create" },
  UPDATE: { zh: "更新", en: "Update" },
  DELETE: { zh: "删除", en: "Delete" },
  ASSIGN: { zh: "分配", en: "Assign" },
  SETTLE: { zh: "结算", en: "Settle" },
  LOCK: { zh: "锁定", en: "Lock" },
  RELEASE: { zh: "释放", en: "Release" },
};

interface LocalOnlineStatus {
  binding: { flight_id: string; briefing?: DispatchBriefing | null } | null;
  pending: OutboxBatchItem[];
  items: OutboxBatchItem[];
}

export function Online() {
  const { tr } = useI18n();
  const [state, setState] = useState<OnlineState | null>(() => loadOnline());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [health, setHealth] = useState<{ status: string; version: string } | null>(null);
  const [flights, setFlights] = useState<OnlineFlight[]>([]);
  const [roster, setRoster] = useState<OnlineRoster | null>(null);
  const [events, setEvents] = useState<SyncEvent[]>([]);
  const [lastSync, setLastSync] = useState<string>("");
  const [briefing, setBriefing] = useState<DispatchBriefing | null>(null);
  const [outbox, setOutbox] = useState<OutboxBatchItem[]>([]);
  const [pendingOutbox, setPendingOutbox] = useState<OutboxBatchItem[]>([]);
  const [form] = Form.useForm();

  const flushOutbox = useCallback(async (current: OnlineState, items?: OutboxBatchItem[]) => {
    let queue = items;
    if (!queue) {
      const local = await api<LocalOnlineStatus>("/local/online/status");
      queue = local.pending;
      setOutbox(local.items);
      if (!briefing && local.binding?.briefing) setBriefing(local.binding.briefing);
    }
    const mine = (queue || []).filter(
      (item) => item.server_url.replace(/\/$/, "") === current.server.replace(/\/$/, ""),
    );
    if (!mine.length) {
      setPendingOutbox([]);
      return 0;
    }
    const batchRes = await onlineSyncBatch(current, mine);
    const acked = await api<{ pending: OutboxBatchItem[]; items: OutboxBatchItem[] }>(
      "/local/online/outbox/ack",
      { method: "POST", body: JSON.stringify({ results: batchRes.results }) },
    );
    setPendingOutbox(acked.pending);
    setOutbox(acked.items);
    return batchRes.results.filter((r) => r.status === "ok" || r.status === "duplicate").length;
  }, [briefing]);

  const refresh = useCallback(async (current: OnlineState) => {
    setBusy(true);
    setError("");
    try {
      try {
        const local = await api<LocalOnlineStatus>("/local/online/status");
        setOutbox(local.items);
        setPendingOutbox(local.pending);
        if (local.binding?.briefing) setBriefing(local.binding.briefing);
        if (local.pending.length > 0) {
          const uploaded = await flushOutbox(current, local.pending);
          if (uploaded > 0) {
            message.success(tr(`已自动补传 ${uploaded} 条离线飞行记录`, `Synced ${uploaded} queued outbox item(s)`));
          }
        }
      } catch {
        /* 仅网页预览且未起 aoc-core 时忽略本地 outbox */
      }
      const [flightsData, rosterData] = await Promise.all([
        onlineFlights(current),
        onlineCurrentRoster(current),
      ]);
      setFlights(flightsData);
      setRoster(rosterData);
      const syncRes = await onlineSync(current, onlineCursor());
      setOnlineCursor(syncRes.cursor);
      setLastSync(syncRes.server_time);
      setEvents((prev) => [...syncRes.events.slice(-20), ...prev].slice(0, 40));
      try {
        setHealth(await onlineHealth(current.server));
      } catch {
        setHealth(null);
      }
    } catch (err) {
      setError(err instanceof OnlineError ? err.message : "联机服务不可用");
    } finally {
      setBusy(false);
    }
  }, [flushOutbox, tr]);

  useEffect(() => {
    if (state) void refresh(state);
  }, [state, refresh]);

  const doLogin = async (values: { server: string; username: string; password: string }) => {
    setBusy(true);
    setError("");
    try {
      const next = await loginOnline(values.server.trim(), values.username.trim(), values.password);
      saveOnline(next);
      setState(next);
      message.success(`${next.company.name} · ${next.user.display_name}`);
    } catch (err) {
      setError(err instanceof OnlineError ? err.message : "登录失败");
    } finally {
      setBusy(false);
    }
  };

  const draw = async (flight: OnlineFlight) => {
    if (!state) return;
    setBusy(true);
    setError("");
    try {
      const next = await onlineDraw(state, flight.id);
      setRoster(next);
      message.success(tr(`已抽中 ${flight.flight_number}`, `Drawn ${flight.flight_number}`));
      await refresh(state);
    } catch (err) {
      setError(err instanceof OnlineError ? err.message : "抽班失败");
    } finally {
      setBusy(false);
    }
  };

  const sync = async () => {
    if (!state) return;
    try {
      const result = await onlineSync(state, onlineCursor());
      setOnlineCursor(result.cursor);
      setLastSync(result.server_time);
      setEvents((prev) => [...result.events.slice(-20), ...prev].slice(0, 40));
      message.success(tr(`同步 ${result.events.length} 条事件`, `Synced ${result.events.length} events`));
    } catch (err) {
      setError(err instanceof OnlineError ? err.message : "同步失败");
    }
  };

  const heartbeat = async () => {
    if (!state || !roster) return;
    const lock = (roster as unknown as { lock?: { id: string } }).lock;
    if (!lock) {
      message.info(tr("当前任务没有活动锁", "No active lock"));
      return;
    }
    try {
      await onlineRequest(state, `/api/v1/locks/${lock.id}/heartbeat`, { method: "POST" });
      message.success(tr("锁心跳已续期", "Lock heartbeat refreshed"));
    } catch (err) {
      message.error(err instanceof OnlineError ? err.message : "心跳失败");
    }
  };

  const startLeg = async (leg: OnlineFlight) => {
    if (!state) return;
    setBusy(true);
    setError("");
    try {
      const res = await onlineStartFlight(state, leg.id);
      if (res.briefing) setBriefing(res.briefing);
      try {
        await api("/local/online/bind", {
          method: "POST",
          body: JSON.stringify({
            server_url: state.server,
            flight_id: leg.id,
            roster_id: roster?.id,
            flight_number: leg.flight_number,
            dep_icao: leg.dep_icao,
            arr_icao: leg.arr_icao,
            scheduled_dep_utc: leg.scheduled_dep_utc,
            scheduled_arr_utc: leg.scheduled_arr_utc,
            briefing: res.briefing ?? null,
          }),
        });
      } catch {
        /* 无本地 core 时不影响服务端状态切换 */
      }
      message.success(tr(`已开始执飞 ${leg.flight_number}，签派简报已生成`, `Started ${leg.flight_number}`));
      await refresh(state);
    } catch (err) {
      setError(err instanceof OnlineError ? err.message : "开始执飞失败");
    } finally {
      setBusy(false);
    }
  };

  const viewBriefing = async (leg: OnlineFlight) => {
    if (!state) return;
    setBusy(true);
    try {
      const data = await onlineBriefing(state, leg.id);
      setBriefing(data);
    } catch (err) {
      message.error(err instanceof OnlineError ? err.message : "获取简报失败");
    } finally {
      setBusy(false);
    }
  };

  const abandonLeg = async (leg: OnlineFlight) => {
    if (!state) return;
    setBusy(true);
    try {
      await onlineAbandonFlight(state, leg.id);
      try {
        await api("/local/online/bind", { method: "DELETE" });
      } catch {
        /* ignore */
      }
      setBriefing(null);
      message.info(tr(`已放弃航班 ${leg.flight_number}`, `Abandoned ${leg.flight_number}`));
      await refresh(state);
    } catch (err) {
      message.error(err instanceof OnlineError ? err.message : "放弃失败");
    } finally {
      setBusy(false);
    }
  };

  const quit = async () => {
    if (!state) return;
    await logoutOnline(state);
    setState(null);
    setFlights([]);
    setRoster(null);
    setEvents([]);
    setHealth(null);
    message.success(tr("已退出联机模式", "Signed out"));
  };

  if (!state) {
    return (
      <div style={{ maxWidth: 560, margin: "0 auto" }}>
        <Card title={<Space><CloudServerOutlined />{tr("登录联机模式", "Sign in to online mode")}</Space>}>
          <Alert type="info" showIcon style={{ marginBottom: 16 }}
            message={tr("联机模式由公司服务端托管机队、班期、抽班与结算；个人模式与本机数据不受影响。",
              "Online mode is server-authoritative for fleet, schedule, roster and settlement.")} />
          {error ? <Alert type="error" showIcon message={error} style={{ marginBottom: 12 }} /> : null}
          <Form form={form} layout="vertical" onFinish={doLogin}
            initialValues={{ server: "http://127.0.0.1:8080" }}>
            <Form.Item name="server" label={tr("服务端地址", "Server URL")} rules={[{ required: true }]}>
              <Input placeholder="http://127.0.0.1:8080" />
            </Form.Item>
            <Form.Item name="username" label={tr("用户名", "Username")} rules={[{ required: true }]}>
              <Input autoComplete="username" />
            </Form.Item>
            <Form.Item name="password" label={tr("密码", "Password")} rules={[{ required: true }]}>
              <Input.Password autoComplete="current-password" />
            </Form.Item>
            <Button type="primary" htmlType="submit" block loading={busy}>
              {tr("登录", "Sign in")}
            </Button>
          </Form>
          <div className="muted" style={{ marginTop: 12, fontSize: 12 }}>
            {tr("管理员在网页管理端创建账号或生成邀请码；飞行员在此登录。",
              "Admins create accounts in the web console; pilots sign in here.")}
          </div>
        </Card>
      </div>
    );
  }

  return (
    <Space direction="vertical" size={14} style={{ width: "100%" }}>
      {error ? <Alert type="error" showIcon message={error} closable onClose={() => setError("")} /> : null}
      <Card
        title={<Space><CloudServerOutlined />{state.company.name}
          <Tag color={health ? "green" : "default"}>{health ? `v${health.version}` : tr("离线", "offline")}</Tag>
        </Space>}
        extra={<Space>
          <Button icon={<SyncOutlined />} onClick={sync}>{tr("同步", "Sync")}</Button>
          <Button icon={<ReloadOutlined />} loading={busy} onClick={() => refresh(state)}>
            {tr("刷新", "Refresh")}
          </Button>
          <Button danger icon={<DisconnectOutlined />} onClick={quit}>{tr("退出", "Sign out")}</Button>
        </Space>}>
        <Descriptions size="small" column={4}>
          <Descriptions.Item label={tr("账号", "User")}>{state.user.display_name}</Descriptions.Item>
          <Descriptions.Item label={tr("角色", "Role")}>
            <Tag>{ROLE_LABEL[state.user.role] ? tr(ROLE_LABEL[state.user.role].zh, ROLE_LABEL[state.user.role].en) : state.user.role}</Tag>
          </Descriptions.Item>
          <Descriptions.Item label={tr("公司余额", "Balance")}>
            {state.company.currency} {state.company.balance.toFixed(2)}
          </Descriptions.Item>
          <Descriptions.Item label={tr("上次同步", "Last sync")}>{lastSync || "—"}</Descriptions.Item>
        </Descriptions>
      </Card>

      <Card title={tr("当前联机任务", "Current online roster")}
        extra={roster ? <Button size="small" onClick={heartbeat}>{tr("续期锁", "Heartbeat")}</Button> : null}>
        {!roster ? <Empty description={tr("未抽班", "No active roster")} /> : (
          <>
            <Descriptions size="small" column={3} style={{ marginBottom: 10 }}>
              <Descriptions.Item label={tr("飞机", "Aircraft")}>
                {roster.aircraft ? `${roster.aircraft.registration} (${roster.aircraft.type?.icao || "—"})` : "—"}
              </Descriptions.Item>
              <Descriptions.Item label={tr("状态", "Status")}>
                <Tag color="blue">
                  {ROSTER_LABEL[roster.status] ? tr(ROSTER_LABEL[roster.status].zh, ROSTER_LABEL[roster.status].en) : roster.status}
                </Tag>
              </Descriptions.Item>
              <Descriptions.Item label={tr("锁到期", "Lock expires")}>{roster.expires_at}</Descriptions.Item>
            </Descriptions>
            <Table size="small" rowKey="id" pagination={false} dataSource={roster.legs}
              columns={[
                { title: "#", dataIndex: "sequence", width: 50 },
                { title: tr("航班", "Flight"), dataIndex: "flight_number" },
                { title: tr("航段", "Route"), render: (_: unknown, row: OnlineFlight) => `${row.dep_icao} → ${row.arr_icao}` },
                { title: tr("计划起飞", "ETD"), dataIndex: "scheduled_dep_utc" },
                {
                  title: tr("状态", "Status"),
                  render: (_: unknown, row: OnlineFlight & { leg_status?: string }) => {
                    const status = row.leg_status || "HELD";
                    return <Tag>{LEG_LABEL[status] ? tr(LEG_LABEL[status].zh, LEG_LABEL[status].en) : status}</Tag>;
                  },
                },
                {
                  title: tr("操作", "Action"),
                  width: 210,
                  render: (_: unknown, row: OnlineFlight & { leg_status?: string }) => {
                    const status = row.leg_status || row.status || "HELD";
                    return (
                      <Space size={6}>
                        {status === "HELD" ? (
                          <Button size="small" type="primary" icon={<PlayCircleOutlined />}
                            loading={busy} onClick={() => startLeg(row)}>
                            {tr("开始执飞", "Start")}
                          </Button>
                        ) : null}
                        {status === "IN_FLIGHT" || status === "IN_PROGRESS" ? (
                          <Button size="small" icon={<CompassOutlined />}
                            onClick={() => viewBriefing(row)}>
                            {tr("签派简报", "Briefing")}
                          </Button>
                        ) : null}
                        {status === "HELD" || status === "IN_FLIGHT" || status === "IN_PROGRESS" ? (
                          <Button size="small" danger icon={<StopOutlined />}
                            loading={busy} onClick={() => abandonLeg(row)}>
                            {tr("放弃", "Abandon")}
                          </Button>
                        ) : null}
                      </Space>
                    );
                  },
                },
              ]} />
          </>
        )}
      </Card>

      {briefing ? (
        <Card
          title={<Space><CompassOutlined />{tr("趣味 AOC 签派简报", "Dispatch Briefing")} · {briefing.flight_number}</Space>}
          extra={<Tag color={Math.abs(briefing.delay_minutes) <= 5 ? "green" : "orange"}>{briefing.punctuality}</Tag>}
        >
          <Descriptions size="small" column={3} style={{ marginBottom: 10 }}>
            <Descriptions.Item label={tr("计划撤轮挡 (EOBT)", "EOBT")}>{briefing.eobt_utc}</Descriptions.Item>
            <Descriptions.Item label={tr("实际开始 (AOBT)", "AOBT")}>{briefing.aobt_utc}</Descriptions.Item>
            <Descriptions.Item label={tr("预计到达 (ETA)", "ETA")}>{briefing.eta_utc}</Descriptions.Item>
          </Descriptions>
          {briefing.weather.hazards.length > 0 ? (
            <Alert type="warning" showIcon style={{ marginBottom: 10 }}
              message={tr("航路与起降特殊天气提示", "Weather Advisories")}
              description={briefing.weather.hazards.map((h) => h.summary).join(" ")} />
          ) : (
            <Alert type="success" showIcon style={{ marginBottom: 10 }}
              message={briefing.weather.dep_metar || briefing.weather.arr_metar
                ? tr("实况天气总体平稳", "Weather conditions nominal")
                : tr("暂无实时 METAR（进近前请留意 ATIS）", "No live METAR available; check ATIS before approach")} />
          )}
          <Space direction="vertical" size={6} style={{ width: "100%" }}>
            {briefing.enroute_pois.length > 0 ? (
              <div>
                <strong>{tr("沿途景点：", "Enroute scenery: ")}</strong>
                {briefing.enroute_pois.map((poi) => (
                  <Tag key={poi.name} color="cyan">
                    {poi.name}（约 {poi.progress_pct}% · {poi.side} {poi.offset_nm}nm）— {poi.note}
                  </Tag>
                ))}
              </div>
            ) : null}
            {briefing.destination.foods.length > 0 ? (
              <div>
                <strong>{briefing.destination.city}{tr("美食推荐：", " local food: ")}</strong>
                {briefing.destination.foods.map((food) => <Tag key={food} color="gold">{food}</Tag>)}
              </div>
            ) : null}
            {briefing.destination.tips.length > 0 ? (
              <div className="muted" style={{ fontSize: 12 }}>
                {briefing.destination.tips.join(" ")}
              </div>
            ) : null}
          </Space>
        </Card>
      ) : null}

      {outbox.length > 0 ? (
        <Card
          title={tr(`本地补传队列（待传 ${pendingOutbox.length}）`, `Local outbox (${pendingOutbox.length} pending)`)}
          extra={pendingOutbox.length > 0 ? (
            <Button size="small" type="primary" loading={busy}
              onClick={() => state && void flushOutbox(state).then(() => refresh(state))}>
              {tr("立即补传", "Flush now")}
            </Button>
          ) : null}
        >
          <Table size="small" rowKey="id" pagination={false} dataSource={outbox.slice(0, 10)}
            columns={[
              { title: tr("类型", "Type"), dataIndex: "item_type", width: 90 },
              { title: tr("航班 ID", "Flight"), dataIndex: "flight_id" },
              {
                title: tr("状态", "Status"), dataIndex: "status", width: 100,
                render: (s: string) => <Tag color={s === "SENT" ? "green" : s === "FAILED" ? "red" : "blue"}>{s}</Tag>,
              },
              { title: tr("尝试", "Tries"), dataIndex: "attempts", width: 70 },
              { title: tr("错误", "Error"), dataIndex: "last_error", render: (v: string | null) => v || "—" },
            ]} />
        </Card>
      ) : null}

      <Card title={tr("可抽航班（服务端）", "Available flights (server)")}
        extra={<span className="muted" style={{ fontSize: 12 }}>
          {tr("抽班以服务端为准；同一飞机并发只有一个人成功。", "Server-authoritative roster; one winner per aircraft.")}
        </span>}>
        <Table size="small" rowKey="id" dataSource={flights} pagination={{ pageSize: 8 }}
          columns={[
            { title: tr("航班", "Flight"), dataIndex: "flight_number" },
            { title: tr("航段", "Route"), render: (_: unknown, row: OnlineFlight) => `${row.dep_icao} → ${row.arr_icao}` },
            { title: tr("距离", "Distance"), dataIndex: "distance_nm", render: (v: number) => `${Math.round(v)} NM` },
            { title: tr("计划起飞", "ETD"), dataIndex: "scheduled_dep_utc" },
            { title: "", width: 110, render: (_: unknown, row: OnlineFlight) => (
              <Button size="small" type="primary" disabled={!!roster || busy} onClick={() => draw(row)}>
                {tr("抽中", "Draw")}
              </Button>
            ) },
          ]} />
      </Card>

      <Card title={tr("同步事件", "Sync events")} extra={<span className="muted">cursor {onlineCursor()}</span>}>
        {events.length === 0 ? <Empty description={tr("暂无事件", "No events")} /> : (
          <Table size="small" rowKey="id" pagination={false} dataSource={events}
            columns={[
              { title: "#", dataIndex: "id", width: 70 },
              {
                title: tr("类型", "Kind"), dataIndex: "kind",
                render: (v: string) => <Tag>{EVENT_LABEL[v] ? tr(EVENT_LABEL[v].zh, EVENT_LABEL[v].en) : v}</Tag>,
              },
              { title: tr("对象", "Entity"), render: (_: unknown, row: SyncEvent) => `${row.entity || ""} ${row.entity_id || ""}` },
              { title: tr("时间", "Time"), dataIndex: "created_at" },
            ]} />
        )}
      </Card>
    </Space>
  );
}

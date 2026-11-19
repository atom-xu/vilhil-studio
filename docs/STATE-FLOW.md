# VilHil Studio 状态流与事件流

## 1. 核心单向流

```text
User Action
  -> UI Event
  -> Tool Function
  -> useScene / useDeviceState
  -> Renderer/UI Repaint
```

规则：
1. 不允许组件之间隐式互改状态。
2. 关键业务动作必须有可观测状态。

## 2. 场景执行流（展示模式）

```mermaid
sequenceDiagram
  participant U as User
  participant SB as SceneBar
  participant T as applyScene
  participant S as useScene
  participant R as Renderer

  U->>SB: 点击场景卡片
  SB->>T: onRun(sceneId)
  T->>S: 更新 scene run status = running
  T->>S: 分批更新 device states
  S->>R: 推送最新设备状态
  T->>S: 完成后 status = active
  S->>SB: 订阅状态更新 idle/running/active
```

## 3. 子系统交互流

```mermaid
sequenceDiagram
  participant U as User
  participant B as SubsystemBar
  participant D as useDeviceState

  U->>B: 点击子系统行
  B->>D: setFocusedSubsystem(key)

  U->>B: 点击显隐按钮
  B->>D: toggleSubsystemVisibility(key)
```

规则：
1. 聚焦与显隐分离。
2. 单次点击不触发双语义动作。

## 4. 设备交互流

```mermaid
sequenceDiagram
  participant U as User
  participant UI as DeviceCard/Panel
  participant T as toggleDevice/setDeviceParams
  participant S as useScene

  U->>UI: 点击开关/拖动亮度
  UI->>T: 调用工具函数
  T->>S: 更新设备运行态
  S->>UI: 返回最新状态
```

## 5. 楼层过滤流

```text
Current Level Changed
  -> Scene/Device list recompute by levelId
  -> Proposal/UI panels re-render same scope
  -> Viewer keeps visual scope aligned
```

规则：
1. 禁止画布是 A 楼层而面板显示 B 楼层数据。

## 6. 渲染模式分层 — DeviceRenderMode Context

```text
DeviceRenderModeProvider（mode='base' | 'demo'）
  └─ DeviceRenderer
       ├─ DeviceGeometry（始终渲染，base + demo 共有）
       ├─ DeviceLight（始终渲染）
       └─ DeviceEffects（仅 mode='demo' 时渲染）
            └─ animations/*（13 个独立 effect 文件）
```

规则：
1. `DeviceRenderMode` 是纯 UI 渲染层开关，与 `useScene` / `useDeviceState` 数据流正交。
2. 编辑器后台（`mode='base'`）：无动画、无粒子，保持轻量快速。
3. 演示页（`mode='demo'`）：叠加全部 9 子系统动态效果。
4. 渲染模式变化不触发设备状态变化，两者独立。

Provider 入口：`apps/editor/app/proposal-demo/page.tsx`（`<DeviceRenderModeProvider mode="demo">`）。

## 7. 变更记录

- 2026-04-23: 补充 DeviceRenderMode 渲染模式分层说明。
- 2026-04-17: 新增状态流文档，统一场景/子系统/设备/楼层事件流。

## Studio 运维发布生命周期（2026-11-20）

应用部署流为：干净构建与原生资源清单 → 独立候选（最多两个在线进程）→ 候选业务验收 → 旧冷备离机归档校验 → Studio Nginx 平滑切换 → 正式 HTTPS 校验 → 原当前版排空并停止为冷备 → 已归档旧冷备退役 → PM2 主/备清单读回。切换或收束失败恢复原当前版和入口，停止候选。稳态一版常驻、上一版冷备，只保留两个 release 目录；与项目内容版本、演示房间状态和业务数据库分别管理。实现与操作边界见 `STUDIO-RELEASE-LIFECYCLE.md`。

# Studio 版本收束与发布流程修复

2026-11-20（Asia/Shanghai）。11月19日完成盘点后，用户授权27常驻、26冷备、旧版本离机归档后清理，并要求不操作CRM。

## 执行结果

| 项目 | 结果 |
|---|---|
| 常驻版本 | 27，127.0.0.1:13027，PID 2330，本轮收束期间PID未变 |
| 冷备版本 | 26，已停止，完整目录与生产配置保留 |
| 发布目录 | 27份 → 2份，约5.86GiB → 0.48GiB |
| Studio目录回收 | 约5.38GiB |
| Studio在线进程 | 14个 → 1个，当前RSS约165.1MiB |
| 系统盘最终读回 | 可用14.89GiB，使用率60% |
| 内存最终读回 | 可用1.66GiB，Swap未使用 |
| 持久化清单 | dump.pm2和dump.pm2.bak都只保留27 online、26 stopped |

25个旧release目录与对应PM2定义已移除。最初停用的 `vilhil-studio` PM2定义也已移除，恢复元数据已离机保留。原始安装目录 `/var/www/vilhil-studio-app` 未纳入本次25个release目录删除范围，保留原样。未修改CRM文件、接口、数据库或进程；共享PM2中非Studio应用身份与配置摘要前后一致。

系统盘总量还有本轮范围以外的变化，因此只将实测Studio目录约5.38GiB计为本轮回收，不把全盘差额归因于此操作。

## 离机归档

- 完整归档：`/Users/atom/Documents/VilHil运维归档/Studio/2026-11-19/studio-releases-01-to-25.tar.zst`。
- 大小：352,197,514字节，约335.9MiB。
- SHA-256：`13ca570756eca157d7bd947ac77ce803faf761e6acde309b56448f2c1d0c5558`。
- 覆盖：25个旧release、90,047个文件/目录/软链条目；硬链接内容展开。
- 双端流大小和SHA一致，本机逐成员核对类型、权限、软链目标、文件大小和内容SHA；压缩尾部也检查通过。
- 删除由新退役工具执行，删前再次比较服务器完整源清单，归档缺失、变化或不一致均拒绝删除。
- 归档目录700，归档与凭证600。旧的未完成gzip传输文件已在替代归档验证通过后删除。

凭证同目录 `archive-receipt.json`；Studio-only PM2恢复元数据为 `pm2-studio-before.private.json`。不包含CRM后端文件。

## 业务保全核验

前后只读比较全部通过：

- 12个明确Studio数据表，包含4个方案、2条分享及独立演示、问卷、演示状态和账号摘要。会话/验证临时表及CRM命名映射表未查询。
- 独立演示存储229个文件，218,451,256字节，完整清单摘要一致。
- 正式登录构建 `JaTCcgxAgHzpUg14bl9Sn`、两个样式文件一致。
- 东郡原分享与适老化原分享均正常，HTML摘要一致（仅归一化独立演示到期票据），86项真实资源内容逐一一致。
- 东郡仍为第4版 `rev-48c8eb57e178070c1dd6`，原客户地址未改。
- Studio Nginx文件SHA前后一致，配置语法通过。未切换正式入口、未重载Nginx、未迁移数据库、未改生产密钥。

核验不登录、不调用业务写接口、不执行会递增浏览量的POST。细节见 `docs/tmp/studio-resource-audit-20261119/business-comparison.json`、`final-business.json`、`final-resources.json`。

## 发布流程修复

- 根目录 `deploy.sh` 改为受限生命周期入口，移除旧的Docker/覆盖环境部署路径。
- `deploy/studio-lifecycle.py` 提供plan、seal、stage、activate、retire、verify-receipt；`deploy/studio_archive.py` 提供通用离机归档，不再依赖Git忽略目录的一次性发布脚本。
- 稳态一版常驻、上一版冷备；候选期间最多两个在线进程。旧目录必须有已验证的离机凭证，正式切换后自动退役旧冷备。
- 进程只按再次核对身份的Studio PM2 ID操作；不使用全量stop/delete/reload。主清单与备份清单均更新，防止重启恢复旧进程。
- 新版必须带完整public；static只继承上一版原生清单。26、27均从本机干净构建核对88个原生static，并记录497个完整public文件；没有裁剪现有资源。
- 候选或切换失败恢复原入口并停候选；连接、挂载、越界软链、环境文件越界、外域/CRM回调探测均有阻断。
- 发布入口、BDD、状态流、回退步骤和AGENTS协作规则已同步。

操作步骤见 [Studio发布与旧版本退役](./STUDIO-RELEASE-LIFECYCLE.md)。

## 验证与自检

45项安全测试全过，包含真实HTTP的Turbopack资源名、真实zstd往返及坏尾部测试；另在服务器以8个条目的自有隔离目录实测“归档→凭证→退役”，成功并移除测试目录，27的PID不变。

执行 `bun run --cwd apps/editor check-types`，仍为原有36项诊断；本轮没有修改应用代码、Pascal、业务schema或UI。新增Python单文件均少于800行，无密钥值硬编码；已对照CODE-REVIEW检查安全边界、导出/字段等适用项，Three.js/React检查不适用。本轮未提交或推送工作区已有的其他修改。

连接失联后读到服务器启动时间为2026-11-19 23:59:37；本轮没有执行reboot或27重启。恢复连接后重新取得完整业务基线，再执行收束；上述一致性结果对应本次收束前后，未推断此次服务器重启的原因。

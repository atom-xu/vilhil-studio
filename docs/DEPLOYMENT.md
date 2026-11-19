# VilHil Studio 正式站发布

2026-11-20 核对，正式域名为 `https://studio.vilhil.cn`。

## 当前运行方式

- ECS 的 Nginx 站点配置：`/etc/nginx/sites-enabled/studio.vilhil.cn`。
- 活动 PM2 进程：`vilhil-studio-generic-remote-20261119-27`，监听 `127.0.0.1:13027`。
- 活动部署包：`/var/www/vilhil-studio-releases/studio-generic-remote-20261119-27/standalone`，应用位于其 `docs/tmp/studio-generic-remote-20261119/source/apps/editor`。
- 上一版 `vilhil-studio-generic-remote-20261119-26`（13026）已停止，保留冷备；回退时先启动并检查健康。独立演示使用 `/var/lib/vilhil-studio/demos`，此目录在发布包之外。

2026-11-20 起统一通过根目录 `deploy.sh` 执行受限发布工具，详见 [Studio 发布与旧版本退役](./STUDIO-RELEASE-LIFECYCLE.md)。稳态只有当前版常驻、上一版冷备，系统盘只留两个 release；更早版本必须离机归档校验后退役。服务器变更显式使用 `--apply`，不操作 CRM 或业务数据。

## 版本与静态资源保留

保留上一版冷备和本次原 Nginx 配置；更旧版本离机归档。新版本携带完整 public，兼容 static 只继承上一版原生清单，不能递归复制全部历史。

## 回退

当前 27 版回退至 26 版：先定向启动 26 的 `ecosystem.private.json`，确认 13026 健康，再恢复 `/var/www/vilhil-studio-releases/studio-generic-remote-20261119-27/nginx-before.conf` 对应的 Studio 站点配置，执行 `nginx -t` 后平滑 reload。正式 HTTPS 验证通过并排空后停止 27，保存 PM2 主/备清单。无数据库迁移，不恢复整库；东郡内容版本另在版本管理处理。

## 2026-11-20 版本收束

按用户授权，仅Studio：27保持常驻，26停止冷备，25个旧release完整离机归档并逐项核验后退役。发布目录约5.86GiB降至0.48GiB，回收约5.38GiB；两份PM2持久化清单均只留27 online、26 stopped。4个方案、2条原分享、独立演示存储和86项分享资源摘要前后一致，未操作CRM。45项安全测试及真实隔离目录的归档/退役链路通过。过程、归档与实测数值见 [版本收束记录](./STUDIO-RESOURCE-CLEANUP-2026-11-20.md)。

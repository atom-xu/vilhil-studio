# Studio 发布与旧版本退役

2026-11-20 制定（11月19日盘点后）。正式站使用 PM2 + Next.js standalone，统一从根目录 `deploy.sh` 调用 `deploy/studio-lifecycle.py`。历史 Docker 脚本不再用于正式站。

## 保留规则与边界

- 稳态一个 Studio 常驻进程，上一版停止冷备；候选验收期间最多两个在线进程。稳态系统盘只留当前版和上一版。
- 即将淘汰的目录直接离机归档，不在服务器系统盘生成大归档。归档、逐文件校验、删前源清单核对全部通过后才删除。
- 删除仅限 `/var/www/vilhil-studio-releases/<studio-release-id>`。共享业务存储 `/var/lib/vilhil-studio`、生产数据库、CRM 和其他应用均不在操作范围。
- 只按再次核对身份的 Studio PM2 ID 操作。禁止全量 stop/delete/reload；其他应用的共享进程元数据须保持一致。
- 服务器变更须显式 `--apply`，否则仅校验与计划。本机 `seal` 是制作产物的显式动作。
- `archive` 是明确的本机归档动作，不改变服务器文件或进程；在给定容器下新建私有归档子目录，不修改既有目录权限。
- 有旧路由引用、未排空连接、保留版本跨旧目录软链、目录挂载或健康异常时拒绝退役。

本次常驻 `studio-generic-remote-20261119-27`（13027），冷备 `studio-generic-remote-20261119-26`（13026）。冷备保留完整目录、生产环境和 ecosystem。原始应用目录 `/var/www/vilhil-studio-app` 不属于本次25个release删除清单。

## 命令入口

在本机仓库运行：

```bash
bash deploy.sh plan --host root@47.97.111.79 \
  --current studio-generic-remote-20261119-27 \
  --previous studio-generic-remote-20261119-26

bash deploy.sh verify-receipt --host root@47.97.111.79 \
  --receipt /absolute/local/path/archive-receipt.json

bash deploy.sh retire --host root@47.97.111.79 \
  --current studio-generic-remote-20261119-27 \
  --previous studio-generic-remote-20261119-26 \
  --receipt /absolute/local/path/archive-receipt.json
```

生成下一次需要的离机凭证，使用通用归档入口；`--archive-release` 可重复提供：

```bash
bash deploy.sh archive --host root@47.97.111.79 \
  --archive-release <即将淘汰且已经停止的Studio版本ID> \
  --directory /absolute/local/archive-container
```

返回实际归档和 receipt 路径。它直接传输到本机，验证双端流哈希、逐项 tar 内容以及归档前后源清单；不生成服务器归档文件。

检查计划后，给同一条 `retire` 增加 `--apply`。工具在本机重验归档，在服务器重验源清单，定向删除旧PM2定义，保存主清单和备份清单，再删除已归档目录。无归档、归档损坏或源变化时拒绝删除，不按修改时间猜测可删对象。

凭证含主机、发布根、精确release列表、离机归档绝对路径/字节数/SHA-256、逐文件/目录/软链清单及其SHA-256。归档保留权限和软链，硬链接展开；逐项核对类型、权限、大小、内容哈希。归档目录权限700，归档和凭证600，可能含历史生产配置，不上传公开服务。

通用归档入口默认生成 tar.gz。本次25版批量归档使用已有 zstd 的长窗口压缩，保存为 tar.zst，tar 内部目录与元数据不变。验证器支持两种格式；tar.zst 在本机使用 zstd 流解码，并检查完整压缩尾部及进程退出码。恢复历史版本前先运行 verify-receipt，再将完整归档解到私有临时目录，只将目标版本恢复到 Studio release 根目录；不向业务存储或其他应用目录解压。

## 后续发布

1. 隔离构建完整Linux x64 standalone、匹配原生依赖、完整public、原生static、release-manifest，不打包本机环境和业务数据。
2. 继承兼容资源前在本机运行 `bash deploy.sh seal --directory /absolute/release-artifact --app-relative apps/editor`。路径与release-manifest一致；生成 `lifecycle-assets.json`，记录本版原生static及完整public哈希。
3. 上传新目录。执行 `stage --host ... --current <当前版> --previous <冷备版> --release <候选版> --port <新端口>`，先检查再加 `--apply`。候选复用生产配置，不迁移数据库、不更换密钥；失败候选停止。
4. 候选端口完成本次业务验收，通过前保持原入口。
5. 即将淘汰的冷备目录离机归档并校验，生成只覆盖该目录的凭证。
6. 执行 `activate --host ... --current <当前版> --release <候选版> --receipt <凭证>`，先检查再加 `--apply`。备份Studio Nginx、校验后平滑切换，核对HTTPS构建、样式和固定只读 `--probe`。
7. 排空后原当前版停止成为冷备，旧冷备核验归档后退役。切换或收束失败则恢复原入口并停止候选，不留下额外常驻。
   失败候选目录仍需通过 archive、retire 收束；目录未收束时不登记发布完成，也不继续新一轮stage。
8. 读回进程、两个保留目录、PM2两份清单和业务证据，全部符合后登记发布完成。

## 静态兼容窗口

public来自本次完整发布包，禁止递归合并上一版public。兼容static只取上一版原生清单，不再复制其继承的全部历史。新版最多含本版与上一版构建资源。

已有27版的引导：从本机干净27构建提取原生static哈希，与服务器核对；从线上保留目录生成完整public哈希。只新增资源清单，不裁剪正在服务的public/static。禁止把全部历史static重新标成原生。

## 冷备回退

先定向启动26并确认健康：

```bash
pm2 start /var/www/vilhil-studio-releases/studio-generic-remote-20261119-26/ecosystem.private.json
curl --fail http://127.0.0.1:13026/api/health
```

再恢复27目录中 `nginx-before.conf` 对应的Studio站点配置，执行 `nginx -t`、平滑reload并核对正式HTTPS。排空后停止27并保存PM2两份清单。回退应用不恢复整库，不回滚用户方案和独立演示内容。

## 验证

`python3 -m unittest discover -s deploy -p 'test_studio*.py' -v` 使用隔离fixture验证越界拒绝、无归档不删除、损坏/变化拒绝、失败回退、单进程稳态和有限资源继承，不连接生产。

本次业务核验比较Studio明确表摘要、独立演示存储、正式健康/登录构建、两份原匿名分享HTML及完整资源。不登录、不执行增加浏览量的POST、不触发CRM流程。结果和凭证在 `docs/tmp/studio-resource-audit-20261119/`，实际结果以收束记录为准。
